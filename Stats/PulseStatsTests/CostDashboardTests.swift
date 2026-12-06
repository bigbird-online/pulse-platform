import AppKit
import SwiftUI
import XCTest
import zlib
@testable import PulseStats

final class CostDashboardTests: XCTestCase {
    private func document(_ edit: ((inout [String: Any]) -> Void)? = nil) throws -> CostDashboard {
        let source = try JSONSerialization.jsonObject(with: fixtureData("cost-dashboard-v1")) as! [String: Any]
        var object = source["cost_dashboard"] as! [String: Any]
        edit?(&object)
        var base = try JSONSerialization.jsonObject(with: fixtureData("ok-full")) as! [String: Any]
        base["cost_dashboard"] = object
        return try XCTUnwrap(SnapshotDecoder().decode(JSONSerialization.data(withJSONObject: base)).costDashboard)
    }

    func testRealPythonQueryCarrierDecodesAndDoesNotMakePartialComplete() throws {
        let doc = try document()
        let view = try XCTUnwrap(doc.view(period: .month, dimension: .agent, at: doc.generatedAt))
        XCTAssertEqual(view.sourceSchema, "computecost_collaboration_query/v1")
        XCTAssertNil(view.summary.cost.machineCashUsd)
        XCTAssertTrue(view.summary.cost.isPartial)
        XCTAssertNotNil(view.summary.cost.amount)
        XCTAssertEqual(Set(doc.views.map(\.watermark)).count, 1)
        XCTAssertEqual(doc.views.count, 9)
        XCTAssertTrue(doc.views.allSatisfy { $0.query.scope == "activity" })
    }

    func testEffectiveUsageAndAttributionDiagnosticsAreNotSnapshotFreshness() throws {
        let doc = try document { object in
            var views = object["views"] as! [[String: Any]]
            for index in views.indices {
                var summary = views[index]["summary"] as! [String: Any]
                var usage = summary["usage"] as! [String: Any]
                usage["last_usage_at"] = "2026-09-12T04:00:00Z"
                usage["unassigned_event_count"] = 7
                usage["unassigned_known_total_tokens"] = 12345
                usage["source_details"] = [[
                    "label": "tcloud.runtime.pi", "kind": "pi", "status": "partial",
                    "reason": "native_files_incomplete", "files_seen": 3, "files_read": 3,
                    "files_invalid": 1, "excluded_directories": 2,
                    "latest_usage_at": "2026-09-12T04:00:00Z",
                    "errors": ["incomplete_final_record": 1], "source_ref": "source-test"
                ]]
                summary["usage"] = usage
                views[index]["summary"] = summary
            }
            object["views"] = views
        }
        let usage = try XCTUnwrap(doc.view(period: .month, dimension: .wi, at: doc.generatedAt)?.summary.usage)
        XCTAssertEqual(usage.unassignedEventCount, 7)
        XCTAssertEqual(usage.unassignedKnownTotalTokens, 12345)
        XCTAssertNotEqual(usage.lastUsageAt, doc.generatedAt)
        let source = try XCTUnwrap(usage.sourceDetails?.first)
        XCTAssertEqual(source.label, "tcloud.runtime.pi")
        XCTAssertTrue(source.hasReadFailure)
        XCTAssertEqual(source.filesInvalid, 1)
    }

    /// Usage-source gaps qualify cost: the notice and its detail live in the full
    /// window's statistics, not in the menu card or under the dashboard tiles.
    @MainActor
    func testUsageSourceGapNoticeSitsInTheStatisticsDetail() async throws {
        let doc = try document { object in
            var views = object["views"] as! [[String: Any]]
            for index in views.indices {
                var summary = views[index]["summary"] as! [String: Any]
                var usage = summary["usage"] as! [String: Any]
                usage["source_details"] = [[
                    "label": "tcloud.runtime.pi", "kind": "pi", "status": "partial",
                    "reason": "native_files_incomplete", "files_seen": 3, "files_read": 3,
                    "files_invalid": 1, "excluded_directories": 0,
                    "errors": ["incomplete_final_record": 1], "source_ref": "source-test"
                ]]
                summary["usage"] = usage
                views[index]["summary"] = summary
            }
            object["views"] = views
        }
        XCTAssertNotNil(doc.view(period: .today, dimension: .agent, at: doc.generatedAt))
        let host = NSHostingView(rootView: ScrollView {
            CostDashboardView(document: doc, now: doc.generatedAt, tablePreferences: nil).padding(14)
        }.frame(width: 420, height: 1200))
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 420, height: 1200),
                              styleMask: [.titled], backing: .buffered, defer: false)
        window.contentView = host; window.orderFront(nil); defer { window.orderOut(nil) }
        try await Task.sleep(nanoseconds: 200_000_000); host.layoutSubtreeIfNeeded()
        func find(_ view: NSView, _ id: String) -> NSView? {
            if view.identifier?.rawValue == id { return view }
            return view.subviews.compactMap { find($0, id) }.first
        }
        func frame(_ id: String) throws -> NSRect {
            let view = try XCTUnwrap(find(host, id), id)
            return view.convert(view.bounds, to: host)
        }
        _ = try frame("stats-card-cost")
        XCTAssertNil(find(host, "usage-source-failure-disclosure"), "The menu card keeps only the table")
        let view = try XCTUnwrap(doc.view(period: .today, dimension: .agent, at: doc.generatedAt))
        let detail = NSHostingView(rootView: CostStatisticsDetail(document: doc, view: view, refresh: nil, now: doc.generatedAt)
            .frame(width: 700))
        detail.frame = NSRect(x: 0, y: 0, width: 700, height: 900); detail.layoutSubtreeIfNeeded()
        try await Task.sleep(nanoseconds: 150_000_000); detail.layoutSubtreeIfNeeded()
        XCTAssertNotNil(find(detail, "usage-source-failure-disclosure"))
    }

    func testSubscriptionIsUserConfirmedRateAndDayNotCashOrAllocatedCost() throws {
        let doc = try document()
        let subscription = try XCTUnwrap(doc.subscriptions.first { $0.id == "chatgpt_pro_max" })
        XCTAssertEqual(CostText.decimal(subscription.monthlyAmountUsd), Decimal(200))
        XCTAssertEqual(subscription.billingDay, 14)
        XCTAssertEqual(subscription.status, "active_user_confirmed")
        let retired = try XCTUnwrap(doc.subscriptions.first { $0.id == "claude_code" })
        XCTAssertFalse(retired.active)
        XCTAssertNil(retired.monthlyAmountUsd)
        let view = try XCTUnwrap(doc.view(period: .month, dimension: .wi, at: doc.generatedAt))
        XCTAssertNotEqual(view.summary.cost.amount, Decimal(200))
    }

    func testOraclePublicationValidityIsDisplayableAndALongerOneIsNot() throws {
        let generated = try document().generatedAt
        let iso = ISO8601DateFormatter()
        for (minutes, displayable) in [(45.0, true), (75.0, true), (76.0, false)] {
            let doc = try document { $0["expires_at"] = iso.string(from: generated.addingTimeInterval(minutes * 60)) }
            XCTAssertEqual(doc.isDisplayable(at: generated), displayable, "\(minutes) minutes")
        }
    }

    func testExpiredPublicationStaysVisibleWithItsOwnTime() throws {
        let doc = try document()
        let shown = try XCTUnwrap(doc.view(period: .month, dimension: .agent, at: doc.generatedAt))
        XCTAssertNil(doc.notice(at: doc.generatedAt, refresh: nil))
        let later = doc.expiresAt.addingTimeInterval(10 * 60)
        XCTAssertFalse(doc.isFresh(at: later))
        XCTAssertEqual(doc.view(period: .month, dimension: .agent, at: later), shown)
        let notice = try XCTUnwrap(doc.notice(at: later, refresh: nil))
        XCTAssertEqual(notice.headline, "数据截至 " + StatsFormat.clockBeijing(doc.generatedAt) + "（已过期 10 分钟）")
        XCTAssertNil(notice.day)
    }

    func testRetainedNoticeNamesRunningAndFailedRefresh() throws {
        let doc = try document()
        let later = doc.expiresAt.addingTimeInterval(5 * 60)
        let running = CostRefreshStatus(state: "running", startedAt: later.addingTimeInterval(-60), finishedAt: nil, reason: nil)
        XCTAssertTrue(try XCTUnwrap(doc.notice(at: later, refresh: running)).headline.hasSuffix("（已过期 5 分钟｜刷新中）"))
        let failed = CostRefreshStatus(state: "failed", startedAt: doc.generatedAt.addingTimeInterval(60),
                                       finishedAt: later.addingTimeInterval(-60), reason: "production_ledger_unavailable")
        XCTAssertTrue(try XCTUnwrap(doc.notice(at: later, refresh: failed)).headline
            .hasSuffix("（已过期 5 分钟｜上次刷新失败：生产账本暂不可读写（GitHub））"))
        // A failure before the shown publication says nothing about it.
        let older = CostRefreshStatus(state: "failed", startedAt: doc.generatedAt.addingTimeInterval(-600),
                                      finishedAt: doc.generatedAt.addingTimeInterval(-60), reason: "timeout")
        XCTAssertFalse(try XCTUnwrap(doc.notice(at: later, refresh: older)).headline.contains("失败"))
        XCTAssertNil(doc.notice(at: doc.generatedAt, refresh: failed), "current figures need no notice")
        let partial = CostRefreshStatus(state: "completed", startedAt: doc.generatedAt, finishedAt: doc.generatedAt,
            reason: nil, peers: [.init(id: "tcloud", status: "unreachable_or_invalid", reason: "peer_production_ledger_unavailable"),
                                 .init(id: "mac", status: "read", reason: nil)])
        XCTAssertEqual(partial.peerReason(node: "tcloud"), "远端生产账本暂不可读写（GitHub）")
        XCTAssertNil(partial.peerReason(node: "mac"))
        XCTAssertNil(running.peerReason(node: "tcloud"), "only a completed cycle describes its sources")
        // A pushed peer whose bundles wait was read only partly: the reason names how many.
        let backlog = CostRefreshStatus(state: "completed", startedAt: doc.generatedAt, finishedAt: doc.generatedAt,
            reason: nil, peers: [.init(id: "ownermac", status: "partial", reason: "observation_backlog", deferredBundles: 527)])
        XCTAssertEqual(backlog.peerReason(node: "ownermac"), "观察包积压，分轮读取中，待读 527 包")
        let staleBacklog = CostRefreshStatus(state: "completed", startedAt: doc.generatedAt, finishedAt: doc.generatedAt,
            reason: nil, peers: [.init(id: "ownermac", status: "unreachable_or_invalid", reason: "peer_push_stale",
                                       deferredBundles: 2)])
        XCTAssertTrue(try XCTUnwrap(staleBacklog.peerReason(node: "ownermac")).hasSuffix("，待读 2 包"))
        let marker = CollectionBacklog(status: "partial", reason: "observation_backlog",
                                       peers: [.init(id: "ownermac", deferredBundles: 527)])
        XCTAssertEqual(marker.tileText, "未收齐：ownermac 待读 527 包")
        // Paused by decision: named in every cycle state, never a read failure.
        let paused: [CostRefreshStatus.Peer] = [.init(id: "tcloud", status: "paused", reason: "paused_by_decision"),
                                                .init(id: "oracle-node-1", status: "read", reason: nil)]
        for state in ["running", "completed", "failed"] {
            let status = CostRefreshStatus(state: state, startedAt: doc.generatedAt, finishedAt: doc.generatedAt,
                                           reason: nil, peers: paused)
            XCTAssertEqual(status.pausedReason(node: "tcloud"), "按决定暂停采集")
            XCTAssertEqual(status.pausedPeers.map(\.id), ["tcloud"])
            XCTAssertNil(status.peerReason(node: "tcloud"))
            XCTAssertNil(status.pausedReason(node: "oracle-node-1"))
        }
    }

    func testFutureUnsupportedAndUnavailableShowNoFigures() throws {
        let doc = try document()
        let early = doc.generatedAt.addingTimeInterval(-1)
        XCTAssertNil(doc.view(period: .month, dimension: .agent, at: early))
        XCTAssertNil(doc.notice(at: early, refresh: nil))
        XCTAssertEqual(doc.unavailableReason(at: early), "成本快照时间异常")
        let futureSchema = try document { $0["schema_version"] = "pulse_stats_cost_dashboard/v99" }
        XCTAssertNil(futureSchema.view(period: .month, dimension: .agent, at: doc.expiresAt.addingTimeInterval(60)))
        XCTAssertEqual(futureSchema.unavailableReason(at: doc.generatedAt), "成本数据格式不兼容")
        // One second past the longest publisher validity (75 minutes).
        let longLived = try document { $0["expires_at"] = "2026-09-13T09:15:01Z" }
        XCTAssertNil(longLived.view(period: .month, dimension: .agent, at: doc.generatedAt))
        let empty = try document { $0["status"] = "unavailable"; $0["reason"] = "query_source_unavailable"; $0["views"] = [] }
        XCTAssertNil(empty.notice(at: doc.expiresAt.addingTimeInterval(60), refresh: nil))
        XCTAssertEqual(empty.unavailableReason(at: doc.expiresAt.addingTimeInterval(60)), "协作成本来源暂不可读")
    }

    @MainActor
    func testExpiredCardRendersRetainedFiguresUnderTheNotice() async throws {
        let doc = try document()
        let later = doc.expiresAt.addingTimeInterval(12 * 60)
        let failed = CostRefreshStatus(state: "failed", startedAt: doc.expiresAt, finishedAt: later.addingTimeInterval(-60),
                                       reason: "production_ledger_unavailable")
        let host = NSHostingView(rootView: ScrollView {
            CostDashboardView(document: doc, now: later, refresh: failed, initialPeriod: .month, tablePreferences: nil).padding(14)
        }.frame(width: 420, height: 1200))
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 420, height: 1200),
                              styleMask: [.titled], backing: .buffered, defer: false)
        window.contentView = host; window.orderFront(nil); defer { window.orderOut(nil) }
        try await Task.sleep(nanoseconds: 200_000_000); host.layoutSubtreeIfNeeded()
        func find(_ view: NSView, _ id: String) -> NSView? {
            if view.identifier?.rawValue == id { return view }
            return view.subviews.compactMap { find($0, id) }.first
        }
        XCTAssertNotNil(find(host, "cost-data-notice"))
        XCTAssertNotNil(find(host, "collaboration-cost-amount"))
        XCTAssertNil(find(host, "collaboration-cost-unavailable"), "expiry never blanks the card")
    }

    func testPreviousDayStaysVisibleAsThatDaysData() throws {
        let doc = try document { value in
            value["generated_at"] = "2026-09-14T15:59:00Z"
            value["expires_at"] = "2026-09-14T16:20:00Z"
        }
        let afterMidnight = ISO8601DateFormatter().date(from: "2026-09-14T16:00:01Z")!
        XCTAssertTrue(doc.isFresh(at: afterMidnight))
        XCTAssertNotNil(doc.view(period: .today, dimension: .agent, at: afterMidnight))
        XCTAssertNil(doc.todayActivityView(at: afterMidnight), "yesterday is never called today")
        let notice = try XCTUnwrap(doc.notice(at: afterMidnight, refresh: nil))
        XCTAssertEqual(notice.day, "以下为 9 月 14 日数据")
        XCTAssertEqual(notice.headline, "数据截至 09-14 23:59")
        let expired = try XCTUnwrap(doc.notice(at: afterMidnight.addingTimeInterval(3600), refresh: nil))
        XCTAssertEqual(expired.text, "以下为 9 月 14 日数据 · 数据截至 09-14 23:59（已过期 40 分钟）")
    }

    @MainActor
    func testStoreKeepsShownFiguresUntilNewerContentReplacesThem() async throws {
        func payload(_ edit: ((inout [String: Any]) -> Void)?) throws -> Data {
            let source = try JSONSerialization.jsonObject(with: fixtureData("cost-dashboard-v1")) as! [String: Any]
            var object = source["cost_dashboard"] as! [String: Any]
            edit?(&object)
            var base = try JSONSerialization.jsonObject(with: fixtureData("ok-full")) as! [String: Any]
            base["cost_dashboard"] = object
            base["cost_refresh"] = ["state": "failed", "started_at": "2026-09-13T08:40:00Z",
                                    "finished_at": "2026-09-13T08:50:00Z", "reason": "production_ledger_unavailable"]
            return try JSONSerialization.data(withJSONObject: base)
        }
        let first = try document()
        let clock = CostReplayClock(first.expiresAt.addingTimeInterval(20 * 60))
        let store = SnapshotStore(transport: CostReplayTransport([
            .success(try payload(nil)),
            .success(try payload { $0["status"] = "unavailable"; $0["reason"] = "invalid_cost_snapshot"; $0["views"] = [] }),
            .success(try payload { $0["schema_version"] = "pulse_stats_cost_dashboard/v99" }),
            .success(try payload { $0["generated_at"] = "2026-09-13T09:10:00Z"; $0["expires_at"] = "2026-09-13T09:55:00Z" }),
        ]), now: { clock.now() })
        await store.refresh()
        XCTAssertEqual(store.costDashboard, first)
        XCTAssertEqual(store.costRefresh?.reason, "production_ledger_unavailable")
        XCTAssertTrue(try XCTUnwrap(store.costDashboard?.notice(at: clock.now(), refresh: store.costRefresh))
            .headline.contains("上次刷新失败"))
        await store.refresh()
        XCTAssertEqual(store.costDashboard, first, "an unavailable publication never blanks shown figures")
        await store.refresh()
        XCTAssertEqual(store.costDashboard, first, "an incompatible carrier never blanks shown figures")
        clock.set(ISO8601DateFormatter().date(from: "2026-09-13T09:15:00Z")!)
        await store.refresh()
        XCTAssertEqual(store.costDashboard?.generatedAt, ISO8601DateFormatter().date(from: "2026-09-13T09:10:00Z"))
        XCTAssertNil(store.costDashboard?.notice(at: clock.now(), refresh: store.costRefresh))
    }

    func testInvalidCashCannotBeRescuedByRowsAndUnknownNeverBecomesZero() throws {
        for value in ["NaN", "-1", "1e9", "200garbage", ""] {
            XCTAssertNil(CostText.decimal(value))
        }
        XCTAssertNil(CostText.decimal(nil))
        XCTAssertEqual(CostText.decimal("0"), Decimal.zero)
        let doc = try document { object in
            var views = object["views"] as! [[String: Any]]
            for index in views.indices {
                var summary = views[index]["summary"] as! [String: Any]
                var cost = summary["cost"] as! [String: Any]
                cost["reasons"] = ["join_conflict"]
                summary["cost"] = cost
                views[index]["summary"] = summary
            }
            object["views"] = views
        }
        XCTAssertNil(doc.view(period: .month, dimension: .agent, at: doc.generatedAt))
    }


    func testAmbiguousWorkItemIsPendingVerificationNotCalledConflict() {
        let cost = QueryMachineCost(machineCashUsd: nil, partialMachineCashUsd: "1.25",
            cashBasis: "machine_standard", reasons: ["attribution_unknown"], unpriced: [])
        let wi = CostQueryGroup(key: ["wi": "ambiguous"], cost: cost)
        XCTAssertEqual(wi.title, "WI 待核验")
        XCTAssertEqual(CostTableColumn.wi.text(wi), "WI 待核验")
        let agent = CostQueryGroup(key: ["agent": "ambiguous"], cost: cost)
        XCTAssertEqual(agent.title, "归属冲突")
    }

    func testBrokenOptionalCostDoesNotBreakMainSnapshotDecode() throws {
        var object = try JSONSerialization.jsonObject(with: fixtureData("ok-full")) as! [String: Any]
        object["cost_dashboard"] = ["schema_version": 3, "views": "broken"]
        let changed = try SnapshotDecoder().decode(try JSONSerialization.data(withJSONObject: object))
        let original = try SnapshotDecoder().decode(try fixtureData("ok-full"))
        XCTAssertNil(changed.costDashboard)
        XCTAssertEqual(changed.incidents, original.incidents)
        XCTAssertEqual(changed.alerts, original.alerts)
        XCTAssertEqual(changed.metrics, original.metrics)
    }

    func testProviderCashHasItsOwnCoverageAndNeverBecomesCompleteMonth() throws {
        let doc = try document()
        let provider = try XCTUnwrap(doc.openrouter)
        XCTAssertEqual(provider.coverage, "returned_rows_only")
        XCTAssertEqual(provider.amount(at: doc.generatedAt), Decimal(string: "2.950298"))
        XCTAssertNil(provider.amount(at: doc.generatedAt.addingTimeInterval(86400)))
    }

    func testProviderMonthWithoutReturnedRowsIsZero() throws {
        let doc = try document()
        let provider = try XCTUnwrap(doc.openrouter)
        let empty = CostProviderActivity(status: "available", reason: "not_a_complete_month_bill",
            observedAt: provider.observedAt, monthUtc: provider.monthUtc, coverage: "returned_rows_only",
            usageUsd: "0", requests: 0, firstReturnedDay: nil, lastReturnedDay: nil)
        XCTAssertEqual(empty.amount(at: doc.generatedAt), Decimal(0))
        let unknown = CostProviderActivity(status: "available", reason: "not_a_complete_month_bill",
            observedAt: provider.observedAt, monthUtc: provider.monthUtc, coverage: "returned_rows_only",
            usageUsd: "1", requests: 3, firstReturnedDay: nil, lastReturnedDay: nil)
        XCTAssertNil(unknown.amount(at: doc.generatedAt))
    }

    @MainActor
    func testActualNarrowViewsRenderCostAndProcurementWithoutLegacyBill() async throws {
        let doc = try document()
        for tab in ["collaboration", "procurement"] {
            let hosting = tab == "collaboration"
                ? NSHostingView(rootView: AnyView(CostDashboardView(document: doc, now: doc.generatedAt)))
                : NSHostingView(rootView: AnyView(CostProcurement(document: doc, now: doc.generatedAt)))
            hosting.frame = NSRect(x: 0, y: 0, width: 392, height: 480)
            hosting.layoutSubtreeIfNeeded()
            try await Task.sleep(nanoseconds: 200_000_000)
            hosting.layoutSubtreeIfNeeded()
            var identifiers = Set<String>()
            func visit(_ view: NSView) {
                if let identifier = view.identifier?.rawValue { identifiers.insert(identifier) }
                view.subviews.forEach(visit)
            }
            visit(hosting)
            if tab == "collaboration" { XCTAssertTrue(identifiers.contains("cost-dashboard")) }
            XCTAssertFalse(identifiers.contains("legacy-monthly-cost-title"))
            XCTAssertFalse(identifiers.contains("compute-cost-shadow-title"))
            XCTAssertTrue(identifiers.contains(tab == "collaboration" ? "collaboration-cost-amount" : "procurement-subscription"))
            if let output = Bundle.main.object(forInfoDictionaryKey: "PulseTestRenderDirectory") as? String,
               output.hasPrefix("/"),
               let bitmap = hosting.bitmapImageRepForCachingDisplay(in: hosting.bounds) {
                hosting.cacheDisplay(in: hosting.bounds, to: bitmap)
                if let data = bitmap.representation(using: .png, properties: [:]) {
                    try FileManager.default.createDirectory(atPath: output, withIntermediateDirectories: true)
                    try data.write(to: URL(fileURLWithPath: output).appendingPathComponent("\(tab)-synthetic.png"))
                }
            }
        }
    }
}

// Inputs are generated by the original Python query/publisher/exporter in CI.
// The test App never reads a production cache, native log or SSH endpoint.
private struct CostConsumerReplay {
    let object: [String: Any]
    let payload: Data
    let snapshot: PulseSnapshot
    let document: CostDashboard

    init(_ object: [String: Any]) throws {
        self.object = object
        payload = try JSONSerialization.data(withJSONObject: XCTUnwrap(object["snapshot"]))
        snapshot = try SnapshotDecoder().decode(payload)
        document = try XCTUnwrap(snapshot.costDashboard)
    }
}

private actor CostReplayTransport: SnapshotTransport {
    private var steps: [Result<Data, ErrorBox>]
    init(_ steps: [Result<Data, ErrorBox>]) { self.steps = steps }
    func fetch() async throws -> Data {
        guard !steps.isEmpty else { throw ErrorBox(message: "replay_exhausted") }
        return try steps.removeFirst().get()
    }
}

private final class CostReplayClock: @unchecked Sendable {
    private let lock = NSLock()
    private var value: Date
    init(_ value: Date) { self.value = value }
    func now() -> Date { lock.lock(); defer { lock.unlock() }; return value }
    func set(_ value: Date) { lock.lock(); defer { lock.unlock() }; self.value = value }
}

extension CostDashboardTests {
    private func replays() throws -> [String: CostConsumerReplay] {
        // Existing CI build setting; replay inputs live beside renders.
        guard let renders = Bundle.main.object(forInfoDictionaryKey: "PulseTestRenderDirectory") as? String,
              renders.hasPrefix("/") else {
            throw XCTSkip("Run Stats macOS CI or prepare replay beside PULSE_STATS_RENDER_DIR")
        }
        let root = URL(fileURLWithPath: renders).deletingLastPathComponent().appendingPathComponent("consumer-replay")
        let index = try JSONSerialization.jsonObject(with: Data(contentsOf: root.appendingPathComponent("index.json"))) as! [[String: Any]]
        XCTAssertGreaterThanOrEqual(index.count, 8)
        var result: [String: CostConsumerReplay] = [:]
        for row in index {
            let name = try XCTUnwrap(row["name"] as? String)
            let data = try Data(contentsOf: root.appendingPathComponent(name + ".json"))
            result[name] = try CostConsumerReplay(JSONSerialization.jsonObject(with: data) as! [String: Any])
        }
        return result
    }

    func testStageObjectsVersionsUnitsAndLateLinkFromRealPythonChain() throws {
        let inputs = try replays()
        let doc = try XCTUnwrap(inputs["stage-outputs"]?.document)
        let view = try XCTUnwrap(doc.activityView(period: .today, at: doc.generatedAt))
        let raw = try XCTUnwrap(view.stages)
        let rawOutputs = try XCTUnwrap(raw.outputs)
        XCTAssertTrue(rawOutputs.accepted.isValid(outputs: rawOutputs.items, recordedAt: view.recordedAt), String(describing: rawOutputs.accepted))
        XCTAssertTrue(rawOutputs.items.allSatisfy { $0.isValid })
        XCTAssertEqual(Set(raw.diagnostics!.keys), Set(["membership_conflicts", "revision_conflicts", "shared_refs", "unknown_refs", "unresolved_link_targets", "time_unallocated_refs"]))
        XCTAssertTrue(CostStageGroup.validPartition(rawOutputs.cumulative.groups, items: rawOutputs.items))
        let stage = try XCTUnwrap(view.validStages)
        let outputs = try XCTUnwrap(stage.outputs)
        XCTAssertEqual(stage.status, "recorded_subset")
        XCTAssertFalse(stage.executionAuthority)
        XCTAssertEqual(outputs.items.count, 5)
        XCTAssertEqual(outputs.cumulative.objectCount, 2)
        XCTAssertEqual(outputs.formed.count, 3)
        XCTAssertTrue(outputs.items.allSatisfy { $0.wi == nil })
        let improvement = try XCTUnwrap(outputs.formed.first { $0.contribution == "improved" })
        XCTAssertEqual(improvement.quantity, "1") // Two versions, not two new capabilities.
        XCTAssertEqual(improvement.objectCount, 1)
        XCTAssertEqual(improvement.factRefs.count, 2)
        XCTAssertEqual(outputs.formed.first { $0.contribution == "reused" }?.contributionText, "复用（不计新增）")
        let article = try XCTUnwrap(outputs.formed.first { $0.category == "article" })
        XCTAssertNil(article.quantity)
        XCTAssertEqual(article.quantityText, "数量未知 · paragraph")
        XCTAssertEqual(outputs.accepted.status, "unavailable")
        XCTAssertTrue(view.groups.isEmpty)
        XCTAssertNil(view.summary.cost.amount)
        let linkedDoc = try XCTUnwrap(inputs["stage-linked"]?.document)
        let linked = try XCTUnwrap(linkedDoc.activityView(period: .today, at: linkedDoc.generatedAt))
        XCTAssertGreaterThan(linked.watermark, view.watermark)
        XCTAssertEqual(linked.validStages?.outputs?.formed, outputs.formed)
        XCTAssertTrue(linked.validStages!.outputs!.items.allSatisfy { $0.wi == "wi_20261008_550" })
        let conflictDoc = try XCTUnwrap(inputs["stage-conflict"]?.document)
        let conflict = try XCTUnwrap(conflictDoc.activityView(period: .today, at: conflictDoc.generatedAt)?.validStages)
        XCTAssertEqual(conflict.status, "conflict")
        XCTAssertTrue(conflict.outputs!.items.contains { $0.wiText == "归属冲突" })
        XCTAssertTrue(outputs.items.allSatisfy { $0.wi == nil }) // Old watermark unchanged.
    }

    func testExactAcceptedVersionRequiresFinalWitnessAtTheSameWatermark() throws {
        let doc = try XCTUnwrap(replays()["stage-outputs"]?.document)
        let view = try XCTUnwrap(doc.activityView(period: .today, at: doc.generatedAt))
        let outputs = try XCTUnwrap(view.validStages?.outputs)
        let group = try XCTUnwrap(outputs.formed.first { $0.contribution == "reused" })
        let selected = outputs.items.filter { group.factRefs.contains($0.factRef) }
        let at = try XCTUnwrap(view.recordedAt)
        func accepted(_ mutation: String = "") -> CostStageAccepted {
            let facts = selected.map { output in
                CostStageAcceptance(outputFactRef: output.factRef, objectRef: output.objectRef,
                    versionRef: mutation == "version" ? "ccf1_" + String(repeating: "f", count: 64) : output.versionRef,
                    candidateRef: "ccf1_" + String(repeating: "a", count: 64),
                    verificationRef: mutation == "missing" ? nil : "ccf1_" + String(repeating: "b", count: 64),
                    waiverRef: nil, humanReviewRef: "ccf1_" + String(repeating: "c", count: 64),
                    acceptedAt: mutation == "future" ? at.addingTimeInterval(1) : at,
                    scope: mutation == "scope" ? "intermediate" : "final")
            }
            return CostStageAccepted(status: "recorded_subset", reason: nil,
                objectCount: group.objectCount, groups: [group], items: facts)
        }
        XCTAssertTrue(accepted().isValid(outputs: outputs.items, recordedAt: at))
        for mutation in ["version", "missing", "future", "scope"] {
            XCTAssertFalse(accepted(mutation).isValid(outputs: outputs.items, recordedAt: at), mutation)
        }
    }

    func testStageInvalidAuthorityAndAcceptanceCannotBecomeValidOutput() throws {
        let input = try XCTUnwrap(replays()["stage-outputs"])
        for mutation in ["authority", "acceptance", "duplicate", "period", "quantity"] {
            var object = input.object
            var snapshot = object["snapshot"] as! [String: Any]
            var doc = snapshot["cost_dashboard"] as! [String: Any]
            var views = doc["views"] as! [[String: Any]]
            for index in views.indices {
                var stage = views[index]["stages"] as! [String: Any]
                var outputs = stage["outputs"] as! [String: Any]
                if mutation == "authority" { stage["execution_authority"] = true }
                if mutation == "acceptance" { outputs["accepted"] = ["status": "accepted"] }
                var items = outputs["items"] as! [[String: Any]]
                if mutation == "duplicate" { items.append(items[0]) }
                if mutation == "period" { items[0]["occurred_at"] = "2027-01-01T01:00:00Z" }
                if mutation == "quantity" { items[0]["quantity"] = "1garbage" }
                outputs["items"] = items; stage["outputs"] = outputs; views[index]["stages"] = stage
            }
            doc["views"] = views; snapshot["cost_dashboard"] = doc; object["snapshot"] = snapshot
            let changed = try CostConsumerReplay(object).document
            let view = try XCTUnwrap(changed.activityView(period: .today, at: changed.generatedAt))
            XCTAssertNil(view.validStages, mutation)
        }
        let old = try document()
        XCTAssertTrue(old.views.allSatisfy { $0.stages == nil && $0.validStages == nil })
    }

    @MainActor
    func testActualDashboardHasStageOutputEntryWithoutMachineUsage() async throws {
        let doc = try XCTUnwrap(replays()["stage-outputs"]?.document)
        let view = try XCTUnwrap(doc.activityView(period: .today, at: doc.generatedAt))
        // A valid stage projection is shown in the full window's statistics, not in the menu card.
        let hosting = NSHostingView(rootView: CostStatisticsDetail(document: doc, view: view, refresh: nil, now: doc.generatedAt))
        hosting.frame = NSRect(x: 0, y: 0, width: 392, height: 900)
        hosting.layoutSubtreeIfNeeded()
        try await Task.sleep(nanoseconds: 200_000_000)
        hosting.layoutSubtreeIfNeeded()
        var found = false
        func visit(_ view: NSView) {
            if view.identifier?.rawValue == "stage-output-section" { found = true }
            view.subviews.forEach(visit)
        }
        visit(hosting)
        XCTAssertTrue(found)
    }

    private func assertCost(_ actual: QueryMachineCost, _ expected: [String: Any], _ context: String) {
        XCTAssertEqual(actual.machineCashUsd, expected["machine_cash_usd"] as? String, context)
        XCTAssertEqual(actual.partialMachineCashUsd, expected["partial_machine_cash_usd"] as? String, context)
        XCTAssertEqual(actual.cashBasis, expected["cash_basis"] as? String, context)
        XCTAssertEqual(actual.reasons, expected["reasons"] as? [String], context)
        let unpriced = expected["unpriced"] as! [[String: String]]
        XCTAssertEqual(actual.unpriced.map(\.factRef), unpriced.map { $0["fact_ref"]! }, context)
        XCTAssertEqual(actual.unpriced.map(\.reason), unpriced.map { $0["reason"]! }, context)
        XCTAssertEqual(actual.amount, CostText.decimal(actual.machineCashUsd ?? actual.partialMachineCashUsd), context)
    }

    func testPreparedQueryPublisherExporterSwiftParityForEveryGroup() throws {
        let inputs = try replays()
        for (name, replay) in inputs {
            let doc = replay.document
            XCTAssertEqual(doc.status, replay.object["expected_status"] as? String, name)
            let expected = replay.object["expected"] as! [[String: Any]]
            XCTAssertEqual(doc.views.count, expected.count, name)
            for row in expected {
                let period = try XCTUnwrap(CostPeriod(rawValue: row["period"] as! String))
                let dimension = row["dimension"] as! String
                let resolved = dimension == "activity"
                    ? doc.activityView(period: period, at: doc.generatedAt)
                    : doc.view(period: period, dimension: try XCTUnwrap(CostDimension(rawValue: dimension)), at: doc.generatedAt)
                let view = try XCTUnwrap(resolved, name)
                XCTAssertEqual(view.watermark, row["watermark"] as? Int, name)
                XCTAssertEqual(view.reportSha256, row["report_sha256"] as? String, name)
                let query = row["query"] as! [String: Any]
                XCTAssertEqual(view.query.fromDate, query["from_date"] as? String, name)
                XCTAssertEqual(view.query.toDate, query["to_date"] as? String, name)
                XCTAssertEqual(view.query.timezone, query["timezone"] as? String, name)
                XCTAssertEqual(view.query.groupBy, query["group_by"] as? [String], name)
                let summary = row["summary"] as! [String: Any]
                assertCost(view.summary.cost, summary["cost"] as! [String: Any], name)
                let usage = summary["usage"] as! [String: Any]
                XCTAssertEqual(view.summary.usage.eventCount, usage["event_count"] as? Int, name)
                XCTAssertEqual(view.summary.usage.knownTotalTokens, usage["known_total_tokens"] as? Int, name)
                let groups = row["groups"] as! [[String: Any]]
                XCTAssertEqual(view.groups.count, groups.count, name)
                for (group, original) in zip(view.groups, groups) {
                    XCTAssertEqual(group.key, original["key"] as? [String: String], name)
                    assertCost(group.cost, original["cost"] as! [String: Any], name)
                }
            }
        }
        let many = try XCTUnwrap(inputs["partial-many-groups"]?.document)
        XCTAssertEqual(many.view(period: .month, dimension: .wi, at: many.generatedAt)?.groups.count, 36)
        let conflict = try XCTUnwrap(inputs["conflict-with-priced-groups"]?.document)
        let conflicted = try XCTUnwrap(conflict.view(period: .month, dimension: .agent, at: conflict.generatedAt))
        XCTAssertNil(conflicted.summary.cost.amount)
        XCTAssertTrue(conflicted.groups.contains { $0.cost.amount != nil })
        let zero = try XCTUnwrap(inputs["known-zero"]?.document)
        XCTAssertEqual(zero.view(period: .month, dimension: .wi, at: zero.generatedAt)?.summary.cost.amount, .zero)
        let exact = try XCTUnwrap(inputs["complete"]?.document)
        XCTAssertEqual(exact.view(period: .month, dimension: .wi, at: exact.generatedAt)?.summary.cost.exactAmount,
                       "123.123456789012345678")
    }

    @MainActor
    func testPreparedCostTwoRefreshesFailureRecoveryAndStoreRestart() async throws {
        let inputs = try replays()
        let first = try XCTUnwrap(inputs["partial-many-groups"])
        let next = try XCTUnwrap(inputs["next-watermark"])
        let clock = CostReplayClock(first.document.generatedAt)
        let cache = MemorySnapshotCache()
        let store = SnapshotStore(transport: CostReplayTransport([
            .success(first.payload), .failure(ErrorBox(message: "synthetic_transport_failure")), .success(next.payload)
        ]), cache: cache, now: { clock.now() })
        await store.refresh()
        XCTAssertEqual(store.snapshot?.costDashboard, first.document)
        clock.set(first.document.expiresAt.addingTimeInterval(5))
        await store.refresh()
        if case .cached(_, let expired, _) = store.transportState { XCTAssertTrue(expired) }
        else { XCTFail("transport failure must retain an explicitly cached snapshot") }
        XCTAssertNotNil(store.costDashboard?.view(period: .month, dimension: .wi, at: clock.now()))
        XCTAssertNotNil(store.costDashboard?.notice(at: clock.now(), refresh: nil))
        // The next source publication has a later watermark and remains fresh.
        await store.refresh()
        XCTAssertEqual(store.snapshot?.costDashboard, next.document)
        XCTAssertNotNil(store.snapshot?.costDashboard?.view(period: .month, dimension: .wi, at: clock.now()))
        let restarted = SnapshotStore(transport: CostReplayTransport([
            .failure(ErrorBox(message: "synthetic_offline_restart")), .success(next.payload)
        ]), cache: cache, now: { clock.now() })
        await restarted.refresh()
        XCTAssertEqual(restarted.snapshot?.costDashboard, next.document)
        await restarted.refresh()
        XCTAssertEqual(restarted.snapshot?.costDashboard, next.document)
        XCTAssertEqual(restarted.snapshot?.incidents, first.snapshot.incidents)
        XCTAssertEqual(restarted.snapshot?.alerts, first.snapshot.alerts)
        XCTAssertEqual(restarted.snapshot?.metrics, next.snapshot.metrics)
        let changedIDs: Set<String> = ["usage.today.input_tokens", "usage.today.input_tokens_uncached",
            "usage.today.output_tokens", "usage.today.cache_read_tokens", "usage.today.cache_creation_tokens",
            "usage.by_agent", "usage.today.source_note"]
        XCTAssertEqual(restarted.snapshot?.metrics.filter { !changedIDs.contains($0.id) },
                       first.snapshot.metrics.filter { !changedIDs.contains($0.id) })
        let firstTokens = SnapshotMetrics(first.snapshot).int(MetricID.outputTokens)
        let nextTokens = SnapshotMetrics(next.snapshot).int(MetricID.outputTokens)
        XCTAssertNotEqual(firstTokens, nextTokens)
        XCTAssertEqual(SnapshotMetrics(try XCTUnwrap(restarted.snapshot)).int(MetricID.outputTokens), nextTokens)
    }

    @MainActor
    func testPreparedRealQueryAndLargeGroupNativeViews() async throws {
        let inputs = try replays()
        for name in ["partial-many-groups", "real-pi-query"] where inputs[name] != nil {
            let doc = try XCTUnwrap(inputs[name]?.document)
            for tab in ["collaboration", "procurement"] {
                let view = tab == "collaboration"
                    ? NSHostingView(rootView: AnyView(CostDashboardView(document: doc, now: doc.generatedAt)))
                    : NSHostingView(rootView: AnyView(CostProcurement(document: doc, now: doc.generatedAt)))
                view.frame = NSRect(x: 0, y: 0, width: 392, height: 480)
                view.layoutSubtreeIfNeeded()
                try await Task.sleep(nanoseconds: 200_000_000)
                view.layoutSubtreeIfNeeded()
                var ids = Set<String>()
                func walk(_ node: NSView) {
                    if let id = node.identifier?.rawValue { ids.insert(id) }
                    node.subviews.forEach(walk)
                }
                walk(view)
                XCTAssertTrue(ids.contains(tab == "collaboration" ? "collaboration-cost-amount" : "procurement-subscription"))
                XCTAssertFalse(ids.contains("legacy-monthly-cost-title"))
                let bitmap = try XCTUnwrap(view.bitmapImageRepForCachingDisplay(in: view.bounds))
                view.cacheDisplay(in: view.bounds, to: bitmap)
                let png = try XCTUnwrap(bitmap.representation(using: .png, properties: [:]))
                let output = try XCTUnwrap(Bundle.main.object(forInfoDictionaryKey: "PulseTestRenderDirectory") as? String)
                try FileManager.default.createDirectory(atPath: output, withIntermediateDirectories: true)
                try png.write(to: URL(fileURLWithPath: output).appendingPathComponent("consumer-\(name)-\(tab).png"))
            }
        }
    }
}


extension CostDashboardTests {
    func testFiveIdentityDimensionsAndSeparateTaskCoverageReachSwift() throws {
        let doc = try XCTUnwrap(replays()["five-dimensions"]?.document)
        XCTAssertEqual(doc.views.count, 18)
        for period in CostPeriod.allCases {
            for dimension in CostDimension.allCases {
                let view = try XCTUnwrap(doc.view(period: period, dimension: dimension, at: doc.generatedAt))
                XCTAssertEqual(view.summary.usage.agentUnassignedEventCount, 0)
                XCTAssertEqual(view.summary.usage.agentUnassignedPricedUsd, "0")
                XCTAssertEqual(view.summary.usage.wiUnassignedEventCount, 1)
                XCTAssertNotNil(CostText.decimal(view.summary.usage.wiUnassignedPricedUsd))
                XCTAssertEqual(view.query.groupBy, [dimension.rawValue])
            }
        }
        let agents = try XCTUnwrap(doc.view(period: .today, dimension: .agent, at: doc.generatedAt))
        XCTAssertEqual(Set(agents.groups.map(\.title)), ["Pulse", "Aki"])
        let tasks = try XCTUnwrap(doc.view(period: .today, dimension: .wi, at: doc.generatedAt))
        XCTAssertTrue(tasks.groups.contains { $0.title == "未关联 WI" })
        XCTAssertFalse(agents.groups.contains { $0.title == "Agent 未识别" })
        let entry = try XCTUnwrap(doc.view(period: .today, dimension: .entrypoint, at: doc.generatedAt))
        XCTAssertEqual(Set(entry.groups.map(\.title)), ["Codex App", "飞书"])
    }

    @MainActor
    func testFiveDimensionNarrowViewShowsSeparateMissingAgentAndWI() async throws {
        let doc = try XCTUnwrap(replays()["five-dimensions"]?.document)
        let view = try XCTUnwrap(doc.view(period: .today, dimension: .agent, at: doc.generatedAt))
        let hosting = NSHostingView(rootView: CostStatisticsDetail(document: doc, view: view, refresh: nil, now: doc.generatedAt))
        hosting.frame = NSRect(x: 0, y: 0, width: 392, height: 560)
        hosting.layoutSubtreeIfNeeded()
        try await Task.sleep(nanoseconds: 200_000_000)
        hosting.layoutSubtreeIfNeeded()
        var identifiers = Set<String>()
        func visit(_ view: NSView) {
            if let identifier = view.identifier?.rawValue { identifiers.insert(identifier) }
            view.subviews.forEach(visit)
        }
        visit(hosting)
        XCTAssertFalse(identifiers.contains("cost-agent-unassigned"), "Zero missing Agents is not an exception to repeat")
        XCTAssertTrue(identifiers.contains("cost-wi-unassigned"))
        if let output = Bundle.main.object(forInfoDictionaryKey: "PulseTestRenderDirectory") as? String,
           output.hasPrefix("/"), let bitmap = hosting.bitmapImageRepForCachingDisplay(in: hosting.bounds) {
            hosting.cacheDisplay(in: hosting.bounds, to: bitmap)
            if let data = bitmap.representation(using: .png, properties: [:]) {
                try FileManager.default.createDirectory(atPath: output, withIntermediateDirectories: true)
                try data.write(to: URL(fileURLWithPath: output).appendingPathComponent("five-dimensions-synthetic.png"))
            }
        }
    }
}

extension CostDashboardTests {
    func testActivitySourceExcludesIdleCohortAndNeverFakesJointRows() throws {
        let doc = try XCTUnwrap(replays()["activity-today"]?.document)
        let table = try XCTUnwrap(doc.activityView(period: .today, at: doc.generatedAt))
        XCTAssertEqual(table.groups.count, 1)
        XCTAssertEqual(table.groups.first?.key["agent"], "hestia")
        XCTAssertEqual(table.groups.first?.key["wi"], "wi_20260826_825")
        XCTAssertEqual(table.summary.cost.amount, Decimal(string: "0.53"))
        XCTAssertEqual(doc.activityView(period: .week, at: doc.generatedAt)?.groups.count, 2)
        XCTAssertFalse(table.groups.contains { $0.key["agent"] == "pulse" || $0.key["wi"] == "wi_20260820_568" })
        XCTAssertEqual(doc.activityView(period: .today, at: doc.expiresAt), table)
        let old = try document()
        XCTAssertNil(old.activityView(period: .today, at: old.generatedAt))
        let empty = try XCTUnwrap(replays()["activity-empty"]?.document)
        XCTAssertEqual(empty.activityView(period: .today, at: empty.generatedAt)?.groups.count, 0)
    }

    func testWiColumnDistinguishesCronNoneUnknownAndCanonicalWi() throws {
        let doc = try XCTUnwrap(replays()["activity-today"]?.document)
        let base = try XCTUnwrap(doc.activityView(period: .today, at: doc.generatedAt)?.groups.first)
        let labels = ["cron", "unassigned", "undeclared", "wi_20260901_001"]
        let rows = labels.map { label -> CostQueryGroup in
            var key = base.key; key["wi"] = label
            return CostQueryGroup(key: key, cost: base.cost, usage: base.usage)
        }
        XCTAssertEqual(rows.prefix(3).map { CostTableColumn.wi.text($0) }, ["定时任务", "未关联 WI", "未声明 WI"])
        for (filter, expected) in [("定时", "cron"), ("未关联", "unassigned"), ("未声明 WI", "undeclared")] {
            var selection = CostTableSelection(); selection.filters[.wi] = filter
            XCTAssertEqual(selection.rows(rows).map { $0.key["wi"]! }, [expected])
        }
        XCTAssertEqual(CostTableSelection().rows(rows).count, 4)
    }

    /// Older publications and cached snapshots still carry the retired `none` (非 WI 工作).
    /// It reads under the current classes: a scheduled job's usage as 定时任务, the rest as
    /// 未声明 WI; either way the row is outside any WI and has no WI output.
    func testLegacyNoneRowsReadAsTheCurrentNoWiClasses() throws {
        let cost = QueryMachineCost(machineCashUsd: "1", partialMachineCashUsd: nil,
                                    cashBasis: "openrouter_standard_token_cash", reasons: [], unpriced: [])
        let usage = CostGroupUsage(tokens: [:], eventCount: 2, knownTotalTokens: 20)
        let source = CostAttributionSource(eventCount: 2, pricedMachineCashUsd: "1")
        let declared = CostQueryGroup(key: ["agent": "pulse", "wi": "none"], cost: cost, usage: usage,
                                      attribution: CostAttribution(sources: ["classified": source]))
        let job = CostQueryGroup(key: ["agent": "aki", "wi": "none"], cost: cost, usage: usage,
                                 attribution: CostAttribution(sources: ["scheduled_job": source]))
        XCTAssertEqual(CostTableColumn.wi.text(declared), "未声明 WI")
        XCTAssertEqual(declared.detailHeadline, "未声明 WI")
        XCTAssertEqual(declared.workItemMeaning, "会话没有声明所属 WI，也不是定时任务；金额照计，需补上声明。")
        XCTAssertEqual(CostTableColumn.wi.text(job), "定时任务")
        XCTAssertEqual(job.workItemMeaning, "已核实的定时任务用量，不属于任何 WI。")
        for row in [declared, job] {
            XCTAssertTrue(row.isNonWI)
            XCTAssertFalse(row.hasWorkItemOutput)
            XCTAssertEqual(row.outputText, "—")
        }
        XCTAssertEqual(CostQueryGroup(key: ["wi": "none"], cost: cost).title, "未声明 WI")
        var selection = CostTableSelection(); selection.filters[.wi] = "未声明 WI"
        XCTAssertEqual(selection.rows([declared, job]).count, 1)
    }

    /// The meter publisher's own keys read as plainly as the older ones; needs no replay.
    func testMeterKeysReadInChinese() {
        let cost = QueryMachineCost(machineCashUsd: "1", partialMachineCashUsd: nil,
                                    cashBasis: "openrouter_standard_token_cash", reasons: [], unpriced: [])
        let undeclared = CostQueryGroup(key: ["agent": "hestia", "wi": "undeclared", "entrypoint": "unknown",
                                              "node": "ownermac", "runtime": "codex", "model": "unknown"], cost: cost)
        XCTAssertEqual(CostTableColumn.wi.text(undeclared), "未声明 WI")
        XCTAssertEqual(CostTableColumn.model.text(undeclared), "模型未知")
        XCTAssertEqual(CostTableColumn.entrypoint.text(undeclared), "交互入口未知")
        // A human request without a WI is outside any WI: no PR column.
        XCTAssertTrue(undeclared.isNonWI)
        XCTAssertEqual(undeclared.outputText, "—")
        XCTAssertEqual(CostQueryGroup(key: ["wi": "undeclared"], cost: cost).title, "未声明 WI")
        // No tenant dimension published: the tenant column is hidden, not "租户未知" on every row.
        XCTAssertFalse(CostTableColumn.showsTenant([undeclared]))
        XCTAssertFalse(CostTableColumn.available(in: [undeclared]).contains(.tenant))
        var chosen = CostTableSelection(); chosen.filters = [.tenant: "owner", .agent: "hestia"]; chosen.sortColumn = .tenant
        let limited = chosen.limited(to: CostTableColumn.available(in: [undeclared]))
        XCTAssertEqual(limited.filters, [.agent: "hestia"])        // tenant filter dropped, others kept
        XCTAssertEqual(limited.sortColumn, .amount)                  // tenant sort falls back to amount
        XCTAssertEqual(chosen.limited(to: CostTableColumn.allCases), chosen)
        XCTAssertTrue(CostTableColumn.showsTenant([CostQueryGroup(key: ["tenant": "owner", "agent": "pulse"], cost: cost)]))
        // Native session entrypoints read as they are, never as "unknown".
        XCTAssertEqual(["cli", "sdk", "codex_exec", "codex_app", "pi_cli", "relay", "codex:codex_vscode", "automation"]
            .map { CostQueryGroup(key: ["entrypoint": $0], cost: cost).title },
                       ["命令行", "SDK", "Codex 命令行", "Codex App", "Pi 命令行", "Relay", "Codex（codex_vscode）", "自动任务"])
        XCTAssertEqual(CostQueryGroup(key: ["wi": "unassigned"], cost: cost).title, "未关联 WI")
        XCTAssertEqual(CostTableColumn.wi.text(CostQueryGroup(key: ["wi": "unassigned"], cost: cost)), "未关联 WI")
        XCTAssertEqual(CostAttribution(sources: [
            "undeclared": CostAttributionSource(eventCount: 3, pricedMachineCashUsd: "1"),
            "unattributed": CostAttributionSource(eventCount: 1, pricedMachineCashUsd: "0")]).summary(wi: "unassigned"),
                       "未声明 WI 3 条 · 未关联 WI 1 条")
    }

    func testPublishedWorkItemNamesReachTheRowsThatNameThem() throws {
        let plain = try document()
        let wiView = try XCTUnwrap(plain.views.first { $0.dimension == "wi" && $0.groups.contains { ($0.key["wi"] ?? "").hasPrefix("wi_") } })
        let wi = try XCTUnwrap(wiView.groups.first { ($0.key["wi"] ?? "").hasPrefix("wi_") }?.key["wi"])
        let doc = try document { object in
            object["work_items"] = [["id": wi, "title": "无界工作环境", "summary": NSNull(), "status": "completed"]]
        }
        XCTAssertEqual(doc.workItems?.map(\.id), [wi])
        let named = try XCTUnwrap(doc.views.first { $0.dimension == "wi" }).naming(doc.workItems ?? [])
        XCTAssertEqual(named.groups.first { $0.key["wi"] == wi }?.workItem?.title, "无界工作环境")
        XCTAssertTrue(named.groups.filter { $0.key["wi"] != wi }.allSatisfy { $0.workItem == nil })
        XCTAssertNil(plain.workItems)
    }

    func testWorkItemProjectPageOpensOnlyItsOwnLocalPage() throws {
        let plain = try document()
        let wiView = try XCTUnwrap(plain.views.first { $0.dimension == "wi" && $0.groups.contains { ($0.key["wi"] ?? "").hasPrefix("wi_") } })
        let wi = try XCTUnwrap(wiView.groups.first { ($0.key["wi"] ?? "").hasPrefix("wi_") }?.key["wi"])
        let page = "/Users/me/.local/share/pulse/tools/scl-core/views/\(wi).html"
        let doc = try document { object in
            object["work_items"] = [["id": wi, "title": "项目页", "summary": NSNull(), "status": "active", "project_page": page]]
        }
        let item = try XCTUnwrap(doc.workItems?.first)
        XCTAssertEqual(item.projectPage, page)
        XCTAssertEqual(item.projectPageURL, URL(fileURLWithPath: page))
        let named = try XCTUnwrap(doc.views.first { $0.dimension == "wi" }).naming(doc.workItems ?? [])
        XCTAssertEqual(named.groups.first { $0.key["wi"] == wi }?.workItem?.projectPageURL, URL(fileURLWithPath: page))
        for bad in ["relative/\(wi).html", "/x/../\(wi).html", "/x/wi_20990101_999.html", "/x/\(wi).txt"] {
            XCTAssertNil(CostWorkItem(id: wi, title: "t", summary: nil, status: nil, projectPage: bad).projectPageURL, bad)
        }
        XCTAssertNil(CostWorkItem(id: wi, title: "t", summary: nil, status: nil).projectPageURL)
    }

    /// Clicking the WI cell, in the card or the full window, opens the WI's project page;
    /// other cells, and the WI cell of a row without a WI page, expand the row.
    func testWiCellClickOpensTheProjectPageAndOtherCellsExpand() throws {
        let wi = "wi_20260901_001"
        let page = "/Users/me/.local/share/pulse/tools/scl-core/views/\(wi).html"
        let cost = QueryMachineCost(machineCashUsd: "1", partialMachineCashUsd: nil,
                                    cashBasis: "openrouter_standard_token_cash", reasons: [], unpriced: [])
        var row = CostQueryGroup(key: ["agent": "pulse", "wi": wi], cost: cost)
        row.workItem = CostWorkItem(id: wi, title: "无界工作环境", summary: nil, status: "active", projectPage: page)
        XCTAssertEqual(CostCellClick.on(.wi, row), .openProjectPage(URL(fileURLWithPath: page)))
        for column in CostTableColumn.allCases where column != .wi {
            XCTAssertEqual(CostCellClick.on(column, row), .expand, column.rawValue)
        }
        // Merged Agent × WI rows keep the page.
        var split = CostQueryGroup(key: ["agent": "pulse", "wi": wi, "model": "gpt"], cost: cost)
        split.workItem = row.workItem
        let merged = try XCTUnwrap(CostQueryGroup.workItemRows([row, split]).first)
        XCTAssertNotNil(merged.parts)
        XCTAssertEqual(CostCellClick.on(.wi, merged), .openProjectPage(URL(fileURLWithPath: page)))
        // A WI without a published page expands.
        var noPage = row; noPage.workItem = CostWorkItem(id: wi, title: "t", summary: nil, status: nil)
        XCTAssertEqual(CostCellClick.on(.wi, noPage), .expand)
        // Rows without a WI never open a page, even if a WI record were attached by mistake.
        for value in ["cron:hestia-triage", "none", "undeclared", "unassigned", "ambiguous"] {
            var other = CostQueryGroup(key: ["agent": "pulse", "wi": value], cost: cost)
            other.workItem = row.workItem
            XCTAssertEqual(CostCellClick.on(.wi, other), .expand, value)
        }
    }

    func testWiColumnNamesScheduledJobsAndMarksHolderSupplement() throws {
        let json = #"{"key":{"wi":"cron:hestia-triage"},"cost":{"machine_cash_usd":null,"partial_machine_cash_usd":"1.5","cash_basis":"openrouter_standard_token_cash","reasons":[],"unpriced":[]},"usage":{"tokens":{},"event_count":3,"known_total_tokens":30},"attribution":{"sources":{"declared":{"event_count":2,"priced_machine_cash_usd":"1"},"holder_supplement":{"event_count":1,"priced_machine_cash_usd":"0.5"}},"job":{"id":"hestia-triage","name":"Oikos 30 分钟异常分流"}}}"#
        let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
        let base = try decoder.decode(CostQueryGroup.self, from: Data(json.utf8))
        let attribution = try XCTUnwrap(base.attribution)
        XCTAssertEqual(attribution.sources["holder_supplement"]?.eventCount, 1)
        XCTAssertEqual(attribution.summary(wi: "cron:hestia-triage"), "声明 2 条 · 按会话写入归入 1 条")
        func row(_ wi: String, _ attribution: CostAttribution?) -> CostQueryGroup {
            var key = base.key; key["wi"] = wi
            return CostQueryGroup(key: key, cost: base.cost, usage: base.usage, attribution: attribution)
        }
        let job = row("cron:hestia-triage", attribution)
        // Every scheduler job is "定时任务" in the WI column; the task name is in the row detail.
        XCTAssertEqual(CostTableColumn.wi.text(job), "定时任务")
        XCTAssertEqual(job.detailHeadline, "定时任务")
        XCTAssertEqual(job.workItemMeaning, "定时任务「Oikos 30 分钟异常分流」，由 Relay 调度运行，任务没有配置 WI。")
        // A scheduler job's cell is cut at its tail, a WI ID in the middle.
        XCTAssertTrue(CostTableColumn.wi.truncatesAtTail(job))
        XCTAssertFalse(CostTableColumn.wi.truncatesAtTail(row("wi_20260901_001", attribution)))
        XCTAssertFalse(CostTableColumn.agent.truncatesAtTail(job))
        XCTAssertEqual(job.outputText, "—")
        XCTAssertEqual(row("cron:other-job", attribution).workItemMeaning, "定时任务「other-job」，由 Relay 调度运行，任务没有配置 WI。")
        // The holder supplement is a colored mark, not a word in the cell.
        var named = row("wi_20260901_001", attribution)
        XCTAssertEqual(CostTableColumn.wi.text(named), "wi_20260901_001")
        named.workItem = CostWorkItem(id: "wi_20260901_001", title: "无界工作环境", summary: "让 Agent 在任何节点工作。", status: "active")
        // The cell is the ID only; the name and purpose open with the row.
        XCTAssertEqual(CostTableColumn.wi.text(named), "wi_20260901_001")
        XCTAssertTrue(named.hasHolderSupplement)
        XCTAssertEqual(named.holderSupplementCount, 1)
        XCTAssertEqual(named.workItem?.statusText, "进行中")
        XCTAssertEqual(CostTableColumn.wi.text(row("wi_20260901_001", nil)), "wi_20260901_001")
        XCTAssertEqual(CostTableColumn.wi.text(row("ambiguous", attribution)), "WI 待核验")
        var selection = CostTableSelection(); selection.filters[.wi] = "定时任务"
        XCTAssertEqual(selection.rows([job, row("cron", nil)]).count, 2)      // 调度任务与旧账本定时任务同一类
    }

    func testNoInteractiveEntrypointLabelKeepsCronAndUnknownDistinct() throws {
        let doc = try XCTUnwrap(replays()["activity-today"]?.document)
        let base = try XCTUnwrap(doc.activityView(period: .today, at: doc.generatedAt)?.groups.first)
        let origins = ["automation", "feishu", "telegram", "codex_app", "cli", "unassigned"]
        let rows = origins.map { origin -> CostQueryGroup in
            var key = base.key; key["wi"] = "cron"; key["entrypoint"] = origin
            return CostQueryGroup(key: key, cost: base.cost, usage: base.usage)
        }
        XCTAssertEqual(CostTableColumn.entrypoint.text(rows[0]), "自动任务")
        XCTAssertEqual(CostTableColumn.wi.text(rows[0]), "定时任务")
        XCTAssertEqual(Array(rows[1...4]).map { CostTableColumn.entrypoint.text($0) },
                       ["飞书", "Telegram", "Codex App", "命令行"])
        XCTAssertNotEqual(CostTableColumn.entrypoint.text(rows[5]), "自动任务")
        // One Agent × WI is one row; an entry filter picks the parts merged into it.
        var selection = CostTableSelection(); selection.filters[.entrypoint] = "自动任务"
        let filtered = selection.rows(rows)
        XCTAssertEqual(filtered.count, 1)
        XCTAssertEqual(filtered.first?.parts?.map { $0.key["entrypoint"] }, ["automation"])
        XCTAssertEqual(filtered.first?.cost.amount, base.cost.amount)
        XCTAssertEqual(CostTableColumn.entrypoint.text(try XCTUnwrap(filtered.first)), "自动任务")
        let all = CostTableSelection().rows(rows)
        XCTAssertEqual(all.count, 1)
        XCTAssertEqual(all.first?.parts?.count, origins.count)
        XCTAssertTrue(CostTableColumn.entrypoint.text(try XCTUnwrap(all.first)).hasSuffix("等 \(origins.count) 种"))
    }

    @MainActor
    func testWholePopoverStaysCompactWhileTableScrollsAndResizes() async throws {
        let inputs = try replays()
        for name in ["activity-today", "real-activity-table"] where inputs[name] != nil {
            let replay = try XCTUnwrap(inputs[name])
            let replayTime = replay.document.generatedAt
            let store = SnapshotStore(transport: CostReplayTransport([.success(replay.payload)]),
                cache: MemorySnapshotCache(snapshot: replay.snapshot), now: { replayTime })
            let browser = CostBrowserState()
            let hosting = NSHostingView(rootView: StatsPopoverView(store: store, tablePreferences: nil, costBrowser: browser))
            let window = NSWindow(contentRect: NSRect(x:0,y:0,width:420,height:580),
                styleMask:[.titled],backing:.buffered,defer:false)
            window.contentView = hosting; window.orderFront(nil)
            defer { window.orderOut(nil) }
            await store.refresh()
            try await Task.sleep(nanoseconds:200_000_000)
            hosting.layoutSubtreeIfNeeded()
            XCTAssertEqual(hosting.fittingSize.width, 420, accuracy:1)
            XCTAssertEqual(hosting.fittingSize.height, 580, accuracy:1)
            func find(_ node:NSView) -> CostGridContainer? {
                if let grid = node as? CostGridContainer { return grid }
                return node.subviews.compactMap(find).first
            }
            XCTAssertNil(find(hosting), "The popover must not embed a second scrolling table")
            browser.openDetails(store: store, preferences: nil)
            let detailWindow = try XCTUnwrap(browser.window)
            defer { detailWindow.close() }
            try await Task.sleep(nanoseconds:100_000_000)
            let detailHost = try XCTUnwrap(detailWindow.contentView)
            detailHost.layoutSubtreeIfNeeded()
            let grid = try XCTUnwrap(find(detailHost))
            let scroll = try XCTUnwrap(grid.table.enclosingScrollView)
            XCTAssertLessThanOrEqual(scroll.bounds.width, detailHost.bounds.width)
            XCTAssertTrue(scroll.hasHorizontalScroller)
            XCTAssertTrue(scroll.autohidesScrollers)
            XCTAssertEqual(grid.table.numberOfColumns,9)
            grid.scrollToVisible(grid.bounds)
            hosting.layoutSubtreeIfNeeded()
            grid.table.tableColumns[1].width = 1300
            hosting.layoutSubtreeIfNeeded()
            grid.table.scrollColumnToVisible(6)
            try await Task.sleep(nanoseconds:100_000_000)
            hosting.layoutSubtreeIfNeeded()
            XCTAssertFalse(try XCTUnwrap(scroll.horizontalScroller).isHidden, "Overflowing columns must keep a visible horizontal control")
            XCTAssertGreaterThan(scroll.contentView.bounds.minX,0)
            XCTAssertTrue(scroll.contentView.bounds.intersects(grid.table.rect(ofColumn:6)))
            let headerClip = try XCTUnwrap(grid.filters.superview as? NSClipView)
            XCTAssertEqual(headerClip.bounds.minX,scroll.contentView.bounds.minX,accuracy:1)
            XCTAssertEqual(hosting.fittingSize.width,420,accuracy:1)
            XCTAssertEqual(window.contentView!.bounds.width,420,accuracy:1)
            grid.scrollToVisible(grid.bounds)
            hosting.layoutSubtreeIfNeeded()
            if let output = Bundle.main.object(forInfoDictionaryKey:"PulseTestRenderDirectory") as? String, !output.isEmpty {
                let url = URL(fileURLWithPath:output).appendingPathComponent("actual-popover-420-\(name)-scrolled.png")
                if let rep = hosting.bitmapImageRepForCachingDisplay(in:hosting.bounds) {
                    hosting.cacheDisplay(in:hosting.bounds,to:rep)
                    try rep.representation(using:.png,properties:[:])?.write(to:url)
                }
            }
        }
    }

    func testTableSortsDecimalNotTextAndKeepsUnpricedActualRows() throws {
        let doc = try XCTUnwrap(replays()["activity-today"]?.document)
        let base = try XCTUnwrap(doc.activityView(period: .today, at: doc.generatedAt)?.groups.first)
        func row(_ amount: String?, wi: String, events: Int = 1) -> CostQueryGroup {
            var key = base.key; key["wi"] = wi
            let cost = QueryMachineCost(machineCashUsd: nil, partialMachineCashUsd: amount,
                cashBasis: "openrouter_standard_token_cash", reasons: ["source_coverage_unknown"], unpriced: [])
            return CostQueryGroup(key: key, cost: cost,
                usage: CostGroupUsage(tokens: base.usage!.tokens, eventCount: events, knownTotalTokens: nil))
        }
        let input = [row("2",wi:"two"), row(nil,wi:"unpriced"),row("10",wi:"ten"),row("0",wi:"zero"),row("100",wi:"idle",events:0)]
        var selection = CostTableSelection()
        XCTAssertEqual(selection.rows(input).map { $0.key["wi"]! }, ["ten","two","zero","unpriced"])
        selection.ascending = true
        XCTAssertEqual(selection.rows(input).map { $0.key["wi"]! }, ["zero","two","ten","unpriced"])
        selection.filters[.amount] = ">=2"
        XCTAssertEqual(selection.rows(input).map { $0.key["wi"]! }, ["two","ten"])
        selection.filters[.amount] = "0..2"
        XCTAssertEqual(selection.rows(input).count, 2)
        selection.filters[.amount] = "未计价"
        XCTAssertEqual(selection.rows(input).first?.key["wi"], "unpriced")
        selection.filters = [.agent: "HESTIA", .wi: "ten", .node: "ownermac"]
        XCTAssertEqual(selection.rows(input).count, 1)
        selection.filters[.agent] = "Pulse"
        XCTAssertEqual(selection.rows(input).count, 0)
    }

    @MainActor
    func testNativeTableColumnOrderFiltersResizeAndPeriodReset() async throws {
        let doc = try XCTUnwrap(replays()["activity-today"]?.document)
        let rows = try XCTUnwrap(doc.activityView(period: .week, at: doc.generatedAt)?.groups)
        let suite = "stats-table-test-" + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let coordinator = CostActivityTable.Coordinator(preferences: defaults)
        let view = CostGridContainer(frame: NSRect(x:0,y:0,width:940,height:290))
        coordinator.connect(view); coordinator.update(rows,scope:"week")
        let window = NSWindow(contentRect:view.frame,styleMask:[.titled],backing:.buffered,defer:false)
        window.contentView = view; window.orderFront(nil)
        defer { window.orderOut(nil) }
        view.layoutSubtreeIfNeeded(); view.filters.layoutSubtreeIfNeeded()
        try await Task.sleep(nanoseconds:100_000_000)
        XCTAssertEqual(view.table.tableColumns.map(\.title), ["租户","Agent","WI","产出","金额","入口","节点","Runtime","模型"])
        XCTAssertTrue(view.table.allowsColumnResizing)
        XCTAssertTrue(view.table.enclosingScrollView!.hasHorizontalScroller)
        let field = try XCTUnwrap(view.filters.subviews.first { $0.identifier?.rawValue == "cost-filter-agent" } as? NSTextField)
        field.stringValue = "Hestia"
        view.filters.controlTextDidChange(Notification(name:NSControl.textDidChangeNotification,object:field))
        XCTAssertEqual(coordinator.visible.count, 1)
        XCTAssertEqual(coordinator.visible.first?.key["agent"], "hestia")
        coordinator.update(rows,scope:"week")
        XCTAssertEqual(coordinator.visible.count, 1, "Natural refresh retains filters")
        coordinator.update(rows,scope:"today")
        XCTAssertEqual(coordinator.visible.count, 2, "Changing period clears the previous filter")
        let column = view.table.tableColumns[1]
        column.width = 281
        coordinator.tableViewColumnDidResize(Notification(name:NSTableView.columnDidResizeNotification,object:view.table))
        let restored = CostGridContainer(frame:view.frame)
        let next = CostActivityTable.Coordinator(preferences:defaults); next.connect(restored)
        XCTAssertEqual(restored.table.tableColumns[1].width, 281, accuracy:1)
        view.table.sortDescriptors = [NSSortDescriptor(key:"agent",ascending:true)]
        XCTAssertEqual(coordinator.selection.sortColumn, .agent)
        XCTAssertTrue(coordinator.selection.ascending)
    }

    @MainActor
    func testActualEightColumnViewsAndCollapsedEvidenceRender() async throws {
        let inputs = try replays()
        var names = ["activity-today", "activity-many", "activity-empty"]
        if inputs["real-activity-table"] != nil { names.append("real-activity-table") }
        for name in names {
            let doc = try XCTUnwrap(inputs[name]?.document)
            for width in [CGFloat(940), CGFloat(392)] {
                let hosting = NSHostingView(rootView: CostDashboardView(document:doc,now:doc.generatedAt,
                    initialPeriod:name == "activity-many" ? .week : .today).padding(16)
                    .background(Color(nsColor: .windowBackgroundColor)).preferredColorScheme(.dark))
                hosting.frame = NSRect(x:0,y:0,width:width,height:570)
                let window = NSWindow(contentRect:hosting.frame,styleMask:[.titled],backing:.buffered,defer:false)
                window.appearance = NSAppearance(named:.darkAqua)
                window.contentView = hosting; window.orderFront(nil)
                hosting.layoutSubtreeIfNeeded()
                try await Task.sleep(nanoseconds:200_000_000)
                hosting.layoutSubtreeIfNeeded()
                var identifiers = Set<String>(); var tables: [NSTableView] = []
                func visit(_ node: NSView) {
                    if let id = node.identifier?.rawValue { identifiers.insert(id) }
                    if let table = node as? NSTableView { tables.append(table) }
                    node.subviews.forEach(visit)
                }
                visit(hosting)
                XCTAssertTrue(identifiers.contains("cost-joint-activity"))
                XCTAssertTrue(identifiers.contains("cost-preview-open-details"))
                XCTAssertFalse(identifiers.contains("cost-statistics-detail"), "Statistics live in the full window")
                XCTAssertTrue(tables.isEmpty,"Preview has no nested table scroll")
                // One line per Agent, every Agent listed: no per-WI rows and no five-row cut on the card.
                let visibleRows=identifiers.filter { $0.hasPrefix("cost-agent-row-") }.count
                let period: CostPeriod = name == "activity-many" ? .week : .today
                let shown = try XCTUnwrap(doc.activityView(period: period, at: doc.generatedAt)).presentationRows
                XCTAssertEqual(visibleRows, CostAgentSummary.summaries(CostTableSelection().rows(shown)).count, name)
                XCTAssertFalse(identifiers.contains { $0.hasPrefix("cost-preview-row-") })
                if name == "activity-empty" { XCTAssertEqual(visibleRows, 0) }
                let bitmap = try XCTUnwrap(hosting.bitmapImageRepForCachingDisplay(in:hosting.bounds))
                hosting.cacheDisplay(in:hosting.bounds,to:bitmap)
                let data = try XCTUnwrap(bitmap.representation(using:.png,properties:[:]))
                let output = try XCTUnwrap(Bundle.main.object(forInfoDictionaryKey:"PulseTestRenderDirectory") as? String)
                try FileManager.default.createDirectory(atPath:output,withIntermediateDirectories:true)
                try data.write(to:URL(fileURLWithPath:output).appendingPathComponent("\(name)-\(Int(width)).png"))
                window.orderOut(nil)
            }
            // The exact eight-column checks remain, now in the actual full window.
            let sampledAt=doc.generatedAt
            let store=SnapshotStore(transport:CostReplayTransport([.success(try XCTUnwrap(inputs[name]).payload)]),
                cache:MemorySnapshotCache(),now:{sampledAt})
            await store.refresh()
            let browser=CostBrowserState(period:name == "activity-many" ? .week : .today)
            browser.openDetails(store:store,preferences:nil)
            let full=try XCTUnwrap(browser.window?.contentView)
            try await Task.sleep(nanoseconds:100_000_000);full.layoutSubtreeIfNeeded()
            func table(_ v:NSView)->NSTableView? { (v as? NSTableView) ?? v.subviews.compactMap(table).first }
            let actual=try XCTUnwrap(table(full))
            XCTAssertEqual(actual.numberOfColumns,9)
            if name == "activity-today" { XCTAssertEqual(actual.numberOfRows,1) }
            if name == "activity-empty" { XCTAssertEqual(actual.numberOfRows,0) }
            if name == "activity-many" { XCTAssertGreaterThan(actual.numberOfRows,5) }
            browser.window?.close()
        }
        let doc = try XCTUnwrap(inputs["activity-today"]?.document)
        let view = try XCTUnwrap(doc.activityView(period: .today, at: doc.generatedAt))
        let expanded = NSHostingView(rootView:CostStatisticsDetail(document:doc,view:view,refresh:nil,now:doc.generatedAt))
        expanded.frame = NSRect(x:0,y:0,width:940,height:1100)
        expanded.layoutSubtreeIfNeeded()
        try await Task.sleep(nanoseconds:150_000_000)
        var found = false
        func walk(_ node:NSView) { if node.identifier?.rawValue == "cost-merged-pull-requests" { found = true }; node.subviews.forEach(walk) }
        walk(expanded); XCTAssertTrue(found, "The full window's statistics keep the kernel PR total")
    }
}

extension CostDashboardTests {
    func testPendingHostUsageIsNotAReadFailureOrCompleteCoverage() {
        func detail(kind: String = "relay_host", status: String = "partial", reason: String? = "host_usage_pending",
                    invalid: Int = 0, errors: [String: Int] = [:]) -> CostSourceDetail {
            CostSourceDetail(label: "fixture", kind: kind, status: status, reason: reason,
                filesSeen: 1, filesRead: 1, filesInvalid: invalid, excludedDirectories: 0,
                latestUsageAt: nil, errors: errors, sourceRef: "fixture")
        }
        XCTAssertTrue(detail().hasPendingUsage)
        XCTAssertFalse(detail().hasReadFailure)
        XCTAssertEqual(detail().status, "partial")
        for failed in [detail(kind: "pi"), detail(status: "unreachable"), detail(reason: nil),
                       detail(invalid: 1), detail(errors: ["source_unreadable": 1])] {
            XCTAssertTrue(failed.hasReadFailure)
            XCTAssertFalse(failed.hasPendingUsage)
        }
        XCTAssertEqual(CostText.reason("host_usage_pending"), "执行尚未结束，完整用量待回报")
    }
}


extension CostDashboardTests {
    func testOutcomeFromHarnessReachesGridWithoutTokenOrReviewCounting() throws {
        let doc = try XCTUnwrap(replays()["outcome-dashboard"]?.document)
        let view = try XCTUnwrap(doc.activityView(period: .today, at: doc.generatedAt))
        XCTAssertEqual(view.validOutcomes?.count, 2)
        XCTAssertEqual(view.activeAgentCount, 2)
        XCTAssertEqual(view.groups.count, 2)
        XCTAssertEqual(view.presentationRows.count, 3)
        XCTAssertEqual(view.summary.usage.eventCount, 2)
        // The real publisher puts the known number in `count` for an `observed` projection:
        // a lower bound, never a fact.
        XCTAssertEqual(view.groups.map { $0.outcomes?.status }, ["observed", "observed"])
        XCTAssertEqual(view.groups.map(\.outcomeCount), [nil, nil])
        XCTAssertEqual(view.groups.map(\.outcomeKnownCount), [1, 1])
        XCTAssertEqual(Set(view.groups.flatMap { $0.outcomes?.refs ?? [] }).count, 1)
        let outputOnly = try XCTUnwrap(view.outcomeOnlyGroups?.first)
        XCTAssertEqual(outputOnly.outcomeKnownCount, 1)
        XCTAssertEqual(outputOnly.usage?.eventCount, 0)
        XCTAssertNil(outputOnly.cost.amount)
        XCTAssertEqual(CostTableColumn.amount.text(outputOnly), "—")
        XCTAssertEqual(view.validOutcomes?.items.first?.statusText, "已接受")
        XCTAssertFalse(view.presentationRows.contains { $0.key["wi"] == "wi_20260820_568" })
        // The output column is the kernel-merged PR count from the real publisher, beside the Outcomes.
        XCTAssertEqual(view.validPullRequests?.count, 2)
        XCTAssertEqual(view.presentationRows.map(\.outputText), ["2 个 PR · ≥1 项成果", "2 个 PR · ≥1 项成果", "≥1 项成果"])
        // Merged per Agent × WI: the WI's PRs and its outcome appear once.
        let merged = CostTableSelection().rows(view.presentationRows)
        XCTAssertEqual(merged.count, 2)
        XCTAssertEqual(Set(merged.map(\.outputText)), ["2 个 PR · ≥1 项成果", "≥1 项成果"])
        XCTAssertEqual(merged.map { $0.outcomes?.status }, ["observed", "observed"], "Merging keeps the coverage")
        // A lower bound does not match an exact count; it meets ">=" conditions.
        var lowerBound = CostTableSelection(); lowerBound.filters[.outcome] = "1 项成果"
        XCTAssertTrue(lowerBound.rows(view.presentationRows).isEmpty)
        lowerBound.filters[.outcome] = "成果 >=1"
        XCTAssertEqual(lowerBound.rows(view.presentationRows).count, 2)
        lowerBound.filters[.outcome] = "=3"
        XCTAssertTrue(lowerBound.rows(view.presentationRows).isEmpty)
        lowerBound.filters[.outcome] = ">=3"
        XCTAssertEqual(lowerBound.rows(view.presentationRows).map { $0.key["wi"] }, ["wi_20260822_730"])
        XCTAssertEqual(merged.compactMap(\.cost.amount).reduce(0, +), view.groups.compactMap(\.cost.amount).reduce(0, +))
        XCTAssertEqual(view.presentationRows.first?.pullRequests?.item?.pullRequests.map(\.reviewText),
                       ["审核 92 分 · 1 轮", "审核 88 分 · 2 轮"])
        XCTAssertEqual(doc.pullRequestAnomalies?.headline, "近 7 天 未经内核合并 1 个 · 直接提交 main 1 个")
        let old = try document()
        XCTAssertNil(old.view(period: .today, dimension: .agent, at: old.generatedAt)?.outcomes)
        XCTAssertNotNil(old.view(period: .today, dimension: .agent, at: old.generatedAt)?.summary.cost.amount)
    }

    func testOutcomeColumnSortsNumbersAndUnknownDoesNotBecomeZero() throws {
        let doc = try XCTUnwrap(replays()["outcome-dashboard"]?.document)
        let base = try XCTUnwrap(doc.activityView(period: .today, at: doc.generatedAt)?.groups.first)
        let counts: [Int?] = [2, 10, 0, nil]
        let rows = counts.enumerated().map { i, count -> CostQueryGroup in
            var row = base
            var key = base.key; key["wi"] = "wi_20260916_00\(i)"
            row = CostQueryGroup(key: key, cost: base.cost, usage: base.usage)
            // The output column is the WI's kernel-merged PR count.
            row.pullRequests = CostRowPullRequests(count: count, item: nil)
            return row
        }
        var selection = CostTableSelection(); selection.sortColumn = .outcome
        XCTAssertEqual(selection.rows(rows).map(\.outputCount), [10,2,0,nil])
        selection.ascending = true
        XCTAssertEqual(selection.rows(rows).map(\.outputCount), [0,2,10,nil])
        selection.filters[.outcome] = ">=2"
        XCTAssertEqual(selection.rows(rows).map(\.outputCount), [2,10])
        selection.filters[.outcome] = "0 个 PR"
        XCTAssertEqual(selection.rows(rows).map(\.outputCount), [0])
        // Without an Outcome record every row says its outcomes are unknown; no number matches them.
        selection.filters[.outcome] = "未提供"
        XCTAssertEqual(selection.rows(rows).count, 4)
        selection.filters[.outcome] = "成果 >=0"
        XCTAssertTrue(selection.rows(rows).isEmpty)
        XCTAssertEqual(rows.map(\.outputText), ["2 个 PR · 成果未提供", "10 个 PR · 成果未提供", "0 个 PR · 成果未提供", "未提供"])
    }

    @MainActor
    func testOutcomeGridHeadingsDetailAndFixedWidth() async throws {
        let replay = try XCTUnwrap(replays()["outcome-dashboard"])
        let doc = replay.document
        let store = SnapshotStore(transport: CostReplayTransport([.success(replay.payload)]),
            cache: MemorySnapshotCache(snapshot: replay.snapshot), now: { doc.generatedAt })
        let browser = CostBrowserState()
        let hosting = NSHostingView(rootView: StatsPopoverView(store: store, tablePreferences: nil, costBrowser: browser))
        let window = NSWindow(contentRect: NSRect(x:0,y:0,width:420,height:580),
            styleMask:[.titled],backing:.buffered,defer:false)
        window.contentView = hosting; window.orderFront(nil)
        defer { window.orderOut(nil) }
        await store.refresh()
        try await Task.sleep(nanoseconds:200_000_000)
        hosting.layoutSubtreeIfNeeded()
        func find<T: NSView>(_ root: NSView, _ type: T.Type) -> T? {
            if let value = root as? T { return value }
            return root.subviews.compactMap { find($0, type) }.first
        }
        func ids(_ root: NSView) -> Set<String> {
            Set(([root.identifier?.rawValue].compactMap { $0 }) + root.subviews.flatMap { Array(ids($0)) })
        }
        func render(_ suffix: String) throws {
            guard let folder = Bundle.main.object(forInfoDictionaryKey:"PulseTestRenderDirectory") as? String,
                  !folder.isEmpty, let rep = hosting.bitmapImageRepForCachingDisplay(in:hosting.bounds) else { return }
            try FileManager.default.createDirectory(atPath: folder,withIntermediateDirectories:true)
            hosting.cacheDisplay(in:hosting.bounds,to:rep)
            try rep.representation(using:.png,properties:[:])?.write(to:URL(fileURLWithPath:folder).appendingPathComponent("outcome-dashboard-420-\(suffix).png"))
        }
        XCTAssertEqual(hosting.fittingSize.width,420,accuracy:1)
        XCTAssertEqual(hosting.fittingSize.height,580,accuracy:1)
        let anchors = ids(hosting)
        for name in ["dashboard-section-heading","outcome-cost-section-heading","dashboard-wi-created","dashboard-merged-prs","dashboard-codex-quota","dashboard-cc-quota"] {
            XCTAssertTrue(anchors.contains(name),name)
        }
        XCTAssertFalse(anchors.contains("outcome-row-detail"))
        XCTAssertNil(find(hosting, CostGridContainer.self))
        XCTAssertTrue(anchors.contains("cost-compact-preview"))
        let rows = try XCTUnwrap(doc.activityView(period:.today,at:doc.generatedAt)).presentationRows
        let agents = CostAgentSummary.summaries(CostTableSelection().rows(rows))
        XCTAssertEqual(anchors.filter { $0.hasPrefix("cost-agent-row-") }.count, agents.count, "One row per Agent")
        try render("overview")
        // Expanding a row is the full window's: the card never shows a row's detail.
        let row = try XCTUnwrap(browser.selection.rows(rows).first)
        browser.select(row)
        try await Task.sleep(nanoseconds:150_000_000)
        hosting.layoutSubtreeIfNeeded()
        XCTAssertFalse(ids(hosting).contains("outcome-row-detail"))
        let selected = browser.selectedRowID
        browser.reconcile(rows)
        XCTAssertEqual(browser.selectedRowID,selected,"A normal refresh preserves the expanded stable row")
        XCTAssertEqual(hosting.fittingSize.width,420,accuracy:1)
    }
}


extension CostDashboardTests {
    func testInvalidOptionalOutcomeDoesNotEraseIndependentCost() throws {
        let replay = try XCTUnwrap(replays()["outcome-dashboard"])
        let old = try XCTUnwrap(replay.document.activityView(period:.today,at:replay.document.generatedAt))
        for broken: Any in ["malformed-extension", ["status":"complete","count":999]] {
            var snapshot = try JSONSerialization.jsonObject(with:replay.payload) as! [String:Any]
            var doc = snapshot["cost_dashboard"] as! [String:Any]
            var views = doc["views"] as! [[String:Any]]
            for index in views.indices where views[index]["dimension"] as? String == "activity" {
                views[index]["outcomes"] = broken
            }
            doc["views"] = views; snapshot["cost_dashboard"] = doc
            let decoded = try SnapshotDecoder().decode(JSONSerialization.data(withJSONObject:snapshot))
            let changed = try XCTUnwrap(decoded.costDashboard?.activityView(period:.today,at:replay.document.generatedAt))
            XCTAssertNil(changed.validOutcomes)
            XCTAssertEqual(changed.summary.cost,old.summary.cost)
            XCTAssertEqual(changed.presentationRows.count,old.groups.count)
            XCTAssertEqual(decoded.incidents,replay.snapshot.incidents)
            XCTAssertEqual(decoded.alerts,replay.snapshot.alerts)
        }
    }
}


extension CostDashboardTests {
    func testNativeOutcomeReplayRetainsNamesCountsAndIndependentCost() throws {
        guard let replay = try replays()["real-native-outcome-readback"] else {
            throw XCTSkip("Real registered-source replay is enabled by outcome_readback only")
        }
        var foundNativeOutput = false
        for period in CostPeriod.allCases {
            let view = try XCTUnwrap(replay.document.activityView(period:period,at:replay.document.generatedAt))
            let outcomes = try XCTUnwrap(view.validOutcomes, "The real Outcome carrier must decode and validate")
            XCTAssertEqual(outcomes.knownCount,Set(outcomes.items.filter(\.counted).map(\.outcomeRef)).count)
            XCTAssertNotEqual(outcomes.status,"conflict", "Do not pass a source hookup which manufactures Outcome conflicts")
            if let count = outcomes.count, count > 0 {
                foundNativeOutput = true
                XCTAssertTrue(outcomes.items.contains { $0.counted && $0.title != nil })
                XCTAssertTrue(view.presentationRows.contains { ($0.outcomeKnownCount ?? 0) > 0 })
            }
            XCTAssertNotNil(view.summary.cost.amount, "Output availability does not discard the existing priced consumption")
            for row in view.presentationRows {
                for ref in row.outcomes?.refs ?? [] {
                    XCTAssertTrue(outcomes.items.contains { $0.outcomeRef == ref && $0.wi == row.key["wi"] })
                }
            }
        }
        XCTAssertTrue(foundNativeOutput,"At least one real period must carry recorded native Outcomes, not only synthetic data")
    }
}


extension CostDashboardTests {
    @MainActor
    func testNativeOutcomeMonthHasRenderableDataAndExpandableRow() async throws {
        guard let replay = try replays()["real-native-outcome-readback"] else {
            throw XCTSkip("Real source replay requires the explicit readback workflow")
        }
        let view = try XCTUnwrap(replay.document.activityView(period:.month,at:replay.document.generatedAt))
        XCTAssertGreaterThan(view.validOutcomes?.count ?? 0,0)
        let browser = CostBrowserState(period: .month)
        let hosting = NSHostingView(rootView: ScrollView {
            CostDashboardView(document:replay.document,now:replay.document.generatedAt,
                initialPeriod:.month,tablePreferences:nil,browser:browser).padding(14)
        }.frame(width:420,height:580))
        let window = NSWindow(contentRect:NSRect(x:0,y:0,width:420,height:580),
            styleMask:[.titled],backing:.buffered,defer:false)
        window.contentView=hosting;window.orderFront(nil);defer { window.orderOut(nil) }
        try await Task.sleep(nanoseconds:150_000_000);hosting.layoutSubtreeIfNeeded()
        func find<T:NSView>(_ root:NSView,_ type:T.Type)->T? {
            if let v=root as? T { return v }
            return root.subviews.compactMap { find($0,type) }.first
        }
        XCTAssertNil(find(hosting,CostGridContainer.self))
        let rows=browser.selection.rows(view.presentationRows)
        XCTAssertTrue(rows.contains { ($0.outcomeKnownCount ?? 0)>0 })
        XCTAssertEqual(hosting.fittingSize.width,420,accuracy:1)
        if let folder=Bundle.main.object(forInfoDictionaryKey:"PulseTestRenderDirectory") as? String,
           !folder.isEmpty,let rep=hosting.bitmapImageRepForCachingDisplay(in:hosting.bounds) {
            hosting.cacheDisplay(in:hosting.bounds,to:rep)
            try rep.representation(using:.png,properties:[:])?.write(to:URL(fileURLWithPath:folder)
                .appendingPathComponent("real-native-outcome-month-420.png"))
        }
        let row=try XCTUnwrap(rows.first { ($0.outcomeKnownCount ?? 0)>0 })
        browser.select(row)
        try await Task.sleep(nanoseconds:150_000_000)
        XCTAssertEqual(browser.selectedRowID,row.id)
        XCTAssertTrue(row.outcomes?.refs.contains { ref in view.validOutcomes?.items.contains { $0.outcomeRef==ref && $0.title != nil } == true } == true)
    }
}


extension CostDashboardTests {
    @MainActor
    func testQuotaDisclosureShowsResetAndReasonOnlyWhenExpanded() async throws {
        let replay = try XCTUnwrap(replays()["outcome-dashboard"])
        let doc = replay.document
        func identifiers(_ root:NSView) -> [String] {
            [root.identifier?.rawValue].compactMap { $0 } + root.subviews.flatMap(identifiers)
        }
        for expanded in [false,true] {
            let view=CostDashboardView(document:doc,now:doc.generatedAt,initialPeriod:.week,
                initialQuotaExpanded:expanded,initialCCQuotaExpanded:expanded,tablePreferences:nil)
            let host=NSHostingView(rootView:ScrollView { view.padding(14) }.frame(width:420,height:580))
            let window=NSWindow(contentRect:NSRect(x:0,y:0,width:420,height:580),styleMask:[.titled],backing:.buffered,defer:false)
            window.contentView=host;window.orderFront(nil)
            defer { window.orderOut(nil) }
            try await Task.sleep(nanoseconds:150_000_000);host.layoutSubtreeIfNeeded()
            let ids=identifiers(host)
            XCTAssertFalse(ids.contains("cost-statistics-detail"), "Statistics live in the full window")
            XCTAssertEqual(ids.contains("codex-quota-reset-detail"),expanded)
            XCTAssertEqual(ids.contains("codex-quota-unavailable"),expanded,"no Codex reading renders its reason, never 0")
            XCTAssertTrue(ids.contains("dashboard-cc-quota"))
            XCTAssertEqual(ids.contains("cc-quota-reset-detail"),expanded)
            XCTAssertEqual(ids.contains("cc-quota-unavailable"),expanded,"no CC reading renders its reason, never 0")
            XCTAssertEqual(host.fittingSize.width,420,accuracy:1)
            if let folder=Bundle.main.object(forInfoDictionaryKey:"PulseTestRenderDirectory") as? String,
               !folder.isEmpty,let image=host.bitmapImageRepForCachingDisplay(in:host.bounds) {
                host.cacheDisplay(in:host.bounds,to:image)
                try image.representation(using:.png,properties:[:])?.write(to:URL(fileURLWithPath:folder)
                    .appendingPathComponent(expanded ? "quota-expanded-420.png" : "details-compact-420.png"))
            }
        }
    }
}


extension CostDashboardTests {
    private func automationFixture(_ transform: ((inout [[String: MetricScalar]]) -> Void)? = nil) -> [Metric] {
        let names = [("morning-news","每日早报"),("daily-companion","每日伴读"),("s1-daily","S1 日复盘"),
                     ("wi-patrol","WI 日巡"),("oikos-daily","Oikos 日检"),("s1-weekly","S1 周复盘"),
                     ("s2-weekly","S2 周复盘"),("s3-weekly","S3 周复盘"),("independent-weekly","独立周对账")]
        var rows: [[String: MetricScalar]] = names.map { id, title in
            ["id": .string(id), "title": .string(title), "owner": .string("fixture-owner"),
             "status": .string("暂停待恢复"), "color": .string("gray"),
             "reason": .string("10-19 决定恢复，至今未部署"), "expectation": .string("本期结果按约定交付"),
             "plan": .string("0 12 * * * (Asia/Shanghai)"),
             "source_at": .string("2026-09-18T00:00:00Z"), "expires_at": .string("2026-09-18T00:45:00Z")]
        }
        transform?(&rows)
        return [Metric(id: "automation.tasks",capabilityID: "automation.service_results",status: .available,
                       value: .rows(rows),unit: "tasks",window: "current",quality: .descriptive,scope: "test")]
    }
    func testAutomationPauseActivationAndExpiredSourceAreNotConfused() {
        let now = OikosNode.date("2026-09-18T00:10:00Z")!
        let model = AutomationTasksViewModel(metrics: SnapshotMetrics(automationFixture()),now: now)
        XCTAssertEqual(model.tasks.count,9)
        XCTAssertTrue(model.tasks.allSatisfy { $0.status == "暂停待恢复" && $0.lamp == .gray })
        let changed = automationFixture { rows in rows[1]["status"] = .string("执行失败"); rows[1]["color"] = .string("red") }
        let active = AutomationTasksViewModel(metrics: SnapshotMetrics(changed),now: now)
        XCTAssertEqual(active.tasks[1].lamp,.red)
        XCTAssertEqual(active.tasks.filter { $0.status == "暂停待恢复" }.count,8)
        let expired = AutomationTasksViewModel(metrics: SnapshotMetrics(automationFixture()),now: now.addingTimeInterval(2700))
        XCTAssertEqual(expired.tasks.count,9)
        XCTAssertTrue(expired.tasks.allSatisfy { $0.lamp == .amber && $0.status == "数据待更新" })
    }
    @MainActor
    func testAutomationNativeFoldedAndExpandedAtRealPanelWidth() async throws {
        let model = AutomationTasksViewModel(metrics: SnapshotMetrics(automationFixture()),now: OikosNode.date("2026-09-18T00:10:00Z")!)
        for expanded in [Set<String>(), Set(["daily-companion"])] {
            let host = NSHostingView(rootView: ScrollView {
                AutomationTasksSection(model: model,initiallyExpanded: expanded,expandedGroups: ["ungrouped"]).padding(14)
            }.frame(width:420,height:580))
            let window=NSWindow(contentRect:NSRect(x:0,y:0,width:420,height:580),styleMask:[.titled],backing:.buffered,defer:false)
            window.contentView=host;window.orderFront(nil)
            defer { window.orderOut(nil) }
            try await Task.sleep(nanoseconds:150_000_000);host.layoutSubtreeIfNeeded()
            func ids(_ view:NSView)->Set<String> {
                Set([view.identifier?.rawValue].compactMap { $0 } + view.subviews.flatMap { Array(ids($0)) })
            }
            let anchors=ids(host)
            for task in model.tasks { XCTAssertTrue(anchors.contains("automation-row-"+task.id)) }
            XCTAssertEqual(anchors.contains("automation-detail-daily-companion"),!expanded.isEmpty)
            XCTAssertFalse(anchors.contains("automation-detail-morning-news"))
            XCTAssertEqual(host.fittingSize.width,420,accuracy:1)
            XCTAssertEqual(host.fittingSize.height,580,accuracy:1)
            if let folder=Bundle.main.object(forInfoDictionaryKey:"PulseTestRenderDirectory") as? String,
               !folder.isEmpty,let rep=host.bitmapImageRepForCachingDisplay(in:host.bounds) {
                try FileManager.default.createDirectory(atPath:folder,withIntermediateDirectories:true)
                host.cacheDisplay(in:host.bounds,to:rep)
                try rep.representation(using:.png,properties:[:])?.write(to:URL(fileURLWithPath:folder).appendingPathComponent("automation-420-\(expanded.isEmpty ? "folded" : "expanded").png"))
            }
        }
    }
    /// Nine service rows as the exporter projects them: the four that do not run sit in「未激活」.
    private func groupedAutomationFixture() -> [Metric] {
        automationFixture { rows in
            let groups = [("content","资讯交付",0),("content","资讯交付",0),("inactive","未激活",6),("inactive","未激活",6),
                          ("patrol","巡检与异常处理",1),("reports","报告与复盘",3),("inactive","未激活",6),("reports","报告与复盘",3),
                          ("inactive","未激活",6)]
            for (i, group) in groups.enumerated() {
                rows[i]["category"] = .string(group.0); rows[i]["category_title"] = .string(group.1)
                rows[i]["category_rank"] = .number(Double(group.2))
                rows[i]["coverage"] = .string("已读 3/3 个节点的任务来源")
                rows[i]["node"] = .string("ownermac")
                if group.0 == "inactive" {
                    rows[i].merge(["plan_head": .string("计划未定"), "plan_sub": .string("未部署 · 暂停"), "node": .string("未运行"),
                                   "category_origin_title": .string(i == 3 || i == 8 ? "巡检与异常处理" : "报告与复盘")]) { $1 }
                } else {
                    rows[i].merge(["status": .string("本轮跳过（有据）"), "color": .string("green"), "reason": .string(""),
                                   "plan_head": .string("每日"), "plan_sub": .string("12:00"), "category_origin_title": .string("")]) { $1 }
                }
            }
            rows[0].merge(["status": .string("文档已送达"), "color": .string("green"), "node": .string("oracle-node-1"),
                           "plan_head": .string("每日"), "plan_sub": .string("06:15"),
                           "last_result_at": .string("2026-09-17T22:17:00Z")]) { $1 }
            rows[1].merge(["status": .string("执行中"), "color": .string("orange"), "node": .string("oracle-node-1")]) { $1 }
            // History stays in the exporter's query fields; the card shows none of it.
            rows[4].merge(["status": .string("执行失败"), "color": .string("red"), "node": .string("ownermac,tcloud"),
                           "attention": .boolean(true), "note": .string("另有 1 项历史待核销，不计入本期状态"),
                           "history": .string("ownermac · oikos-daily · 上期欠交 2 轮（09-16 03:00 执行失败；09-15 03:00 执行失败）")]) { $1 }
            rows[6]["status"] = .string("未获许可")
            rows[7].merge(["status": .string("已执行 · 未核验"), "reason": .string("未配业务结果检查，只能确认程序跑完")]) { $1 }
            rows.append(["id": .string("job:ownermac:ken-heartbeat"), "title": .string("Ken 心跳"), "owner": .string("ken"),
                         "status": .string("结果待核验"), "color": .string("orange"), "node": .string("ownermac"),
                         "source_at": .string("2026-09-18T00:00:00Z"), "expires_at": .string("2026-09-18T00:45:00Z")])
        }
    }
    func testAutomationGroupsByPurposeWithTwoLineColumnsAndGrayIdle() throws {
        let now = OikosNode.date("2026-09-18T00:10:00Z")!
        let model = AutomationTasksViewModel(metrics: SnapshotMetrics(groupedAutomationFixture()), now: now)
        XCTAssertEqual(model.groups.map(\.title), ["资讯交付", "巡检与异常处理", "报告与复盘", "未激活", "用途待确认"])
        XCTAssertEqual(model.groups.map { $0.tasks.count }, [2, 1, 2, 4, 1])
        XCTAssertEqual(model.count, "10 项 · 5 类")
        XCTAssertEqual(model.summary, "1 项失败 · 1 项待核对 · 1 项执行中 · 4 项未激活")
        XCTAssertEqual(model.parts.map(\.lamp), [.red, .amber, .amber, .gray])
        XCTAssertEqual(model.sourceLine, "已读 3/3 个节点的任务来源 · 09-18 08:00 读取 · 北京时间")
        // A folded group names its own problems; a round in progress is not one to check.
        XCTAssertEqual(model.groups.map(\.summary), ["2 项 · 1 执行中", "1 项 · 1 失败：Oikos 日检", "2 项",
            "4 项 · 3 暂停待恢复 · 1 未获许可", "1 项 · 1 待核对：Ken 心跳"])
        XCTAssertEqual(model.groups.map(\.lamp), [.amber, .red, .green, .gray, .amber])
        // A standing gap is the row's own reason, read when the row is opened.
        XCTAssertEqual(model.tasks.first { $0.title == "S3 周复盘" }?.reason, "未配业务结果检查，只能确认程序跑完")
        let morning = model.tasks[0]
        XCTAssertEqual(morning.nodeLine, "oracle-node-1")
        XCTAssertEqual(morning.lastResultLines.0, "09/18"); XCTAssertEqual(morning.lastResultLines.1, "06:17")
        XCTAssertEqual(morning.planHead, "每日"); XCTAssertEqual(morning.planSub, "06:15")
        XCTAssertEqual(model.tasks[4].nodeLine, "ownermac / tcloud")
        XCTAssertEqual(model.tasks[2].nodeLine, "节点待定")
        XCTAssertEqual(model.tasks[2].lastResultLines.0, "—")
        XCTAssertEqual(model.tasks[2].originTitle, "报告与复盘")
        // Not running is gray text, never the orange of a pending check.
        XCTAssertEqual(model.tasks[2].lamp, .gray)
        XCTAssertEqual(AutomationTasksSection.textColor(.gray), .secondary)
        XCTAssertEqual(AutomationTasksSection.textColor(.amber), .orange)
        // An exporter without the new fields keeps every row, under「用途待确认」, with nothing invented.
        let legacy = AutomationTasksViewModel(metrics: SnapshotMetrics(automationFixture { rows in
            rows[1]["expectation"] = nil; rows[1]["reason"] = nil
        }), now: now)
        XCTAssertEqual(legacy.groups.map(\.title), ["用途待确认"]); XCTAssertEqual(legacy.groups[0].tasks.count, 9)
        XCTAssertEqual(legacy.groups[0].summary, "9 项 · 9 未激活"); XCTAssertEqual(legacy.groups[0].lamp, .gray)
        XCTAssertEqual(legacy.tasks[0].planHead, "0 12 * * *"); XCTAssertEqual(legacy.tasks[0].planSub, "Asia/Shanghai")
        XCTAssertEqual([legacy.tasks[1].expectation, legacy.tasks[1].reason, legacy.tasks[1].progress, legacy.tasks[1].originTitle],
                       ["", "", "", ""])
        // An expired source turns every row into「数据待更新」: the rows the exporter filed under「未激活」
        // are then pending, and the folded group names them like any other.
        let expired = AutomationTasksViewModel(metrics: SnapshotMetrics(groupedAutomationFixture()), now: now.addingTimeInterval(2700))
        let stale = try XCTUnwrap(expired.groups.first { $0.id == AutomationTaskGroup.inactiveID })
        XCTAssertEqual(stale.summary, "4 项 · 4 待核对：S1 日复盘、WI 日巡、S2 周复盘、独立周对账")
        XCTAssertEqual(stale.lamp, .amber)
        // Part of a node expired: the pending rows come first, then why the rest do not run.
        let mixed = AutomationTasksViewModel(metrics: SnapshotMetrics(groupedAutomationFixture().map { metric in
            guard case var .rows(rows) = metric.value else { return metric }
            rows[2]["expires_at"] = .string("2026-09-18T00:05:00Z")
            rows[3].merge(["status": .string("执行失败"), "color": .string("red")]) { $1 }
            return Metric(id: metric.id, capabilityID: metric.capabilityID, status: metric.status, value: .rows(rows),
                          unit: metric.unit, window: metric.window, quality: metric.quality, scope: metric.scope)
        }), now: now)
        let partly = try XCTUnwrap(mixed.groups.first { $0.id == AutomationTaskGroup.inactiveID })
        XCTAssertEqual(partly.summary, "4 项 · 1 失败：WI 日巡 · 1 待核对：S1 日复盘 · 1 暂停待恢复 · 1 未获许可")
        XCTAssertEqual(partly.lamp, .red)
        // Nothing to report reads as one calm line.
        let calm = AutomationTasksViewModel(metrics: SnapshotMetrics(automationFixture { rows in
            for i in rows.indices { rows[i]["status"] = .string("已送达"); rows[i]["color"] = .string("green") }
        }), now: now)
        XCTAssertEqual(calm.summary, "本期任务都在按计划运行")
    }
    /// Several long task names failing in one purpose.
    private func longNamesAutomationFixture() -> ([Metric], [String]) {
        let names = ["Muse 自动办理 bot-exchange 字幕请求（ownermac）", "Steward 心跳（每周一核规矩、查数据）",
                     "675 核 11-25 夜跑与 Pulse 合同", "图解播客：周日门禁+成稿+送出"]
        let metrics = automationFixture { rows in
            for i in rows.indices {
                rows[i].merge(["category": .string(i < 4 ? "content" : "reports"), "category_title": .string(i < 4 ? "资讯交付" : "报告与复盘"),
                               "category_rank": .number(i < 4 ? 0 : 3), "status": .string(i < 4 ? "执行失败" : "已送达"),
                               "color": .string(i < 4 ? "red" : "green")]) { $1 }
                if i < 4 { rows[i]["title"] = .string(names[i]) }
            }
        }
        return (metrics, names)
    }
    @MainActor
    func testAutomationFoldedGroupShowsEveryLongFailedTaskName() async throws {
        let (metrics, names) = longNamesAutomationFixture()
        let model = AutomationTasksViewModel(metrics: SnapshotMetrics(metrics), now: OikosNode.date("2026-09-18T00:10:00Z")!)
        XCTAssertEqual(model.groups[0].summary, "4 项 · 4 失败：" + names.joined(separator: "、"))
        for name in names { XCTAssertTrue(model.groups[0].summary.contains(name), name) }
        let host = NSHostingView(rootView: ScrollView {
            AutomationTasksSection(model: model).padding(14)
        }.frame(width: 420, height: 580))
        let window = NSWindow(contentRect: NSRect(x:0,y:0,width:420,height:580), styleMask:[.titled], backing:.buffered, defer:false)
        window.contentView = host; window.orderFront(nil); defer { window.orderOut(nil) }
        try await Task.sleep(nanoseconds: 150_000_000); host.layoutSubtreeIfNeeded()
        func find(_ view: NSView, _ id: String) -> NSView? {
            view.identifier?.rawValue == id ? view : view.subviews.compactMap { find($0, id) }.first
        }
        // The folded summary wraps to as many lines as the names need; nothing is cut at two lines.
        let long = try XCTUnwrap(find(host, "automation-group-content")).frame.height
        let short = try XCTUnwrap(find(host, "automation-group-reports")).frame.height
        XCTAssertGreaterThan(long, short * 2.2, "four long names take more than two lines at 420 wide")
        XCTAssertEqual(host.fittingSize.width, 420, accuracy: 1)
        if let folder = Bundle.main.object(forInfoDictionaryKey: "PulseTestRenderDirectory") as? String,
           !folder.isEmpty, let rep = host.bitmapImageRepForCachingDisplay(in: host.bounds) {
            try FileManager.default.createDirectory(atPath: folder, withIntermediateDirectories: true)
            host.cacheDisplay(in: host.bounds, to: rep)
            try rep.representation(using: .png, properties: [:])?.write(to: URL(fileURLWithPath: folder).appendingPathComponent("automation-groups-long-names.png"))
        }
    }
    @MainActor
    func testAutomationGroupsStartFoldedAndRefreshKeepsWhatTheReaderOpened() async throws {
        final class Box { var value = AutomationDisclosure() }
        let box = Box()
        let binding = Binding(get: { box.value }, set: { box.value = $0 })
        let now = OikosNode.date("2026-09-18T00:10:00Z")!
        func render(_ metrics: [Metric], _ name: String) async throws -> (Set<String>, CGFloat) {
            let model = AutomationTasksViewModel(metrics: SnapshotMetrics(metrics), now: now)
            let host = NSHostingView(rootView: ScrollView {
                AutomationTasksSection(model: model, disclosure: binding).padding(14)
            }.frame(width: 420, height: 580))
            let window = NSWindow(contentRect: NSRect(x:0,y:0,width:420,height:580), styleMask:[.titled], backing:.buffered, defer:false)
            window.contentView = host; window.orderFront(nil); defer { window.orderOut(nil) }
            try await Task.sleep(nanoseconds: 150_000_000); host.layoutSubtreeIfNeeded()
            func ids(_ view: NSView) -> Set<String> {
                Set([view.identifier?.rawValue].compactMap { $0 } + view.subviews.flatMap { Array(ids($0)) })
            }
            func find(_ view: NSView, _ id: String) -> NSView? {
                view.identifier?.rawValue == id ? view : view.subviews.compactMap { find($0, id) }.first
            }
            XCTAssertEqual(host.fittingSize.width, 420, accuracy: 1)
            if let folder = Bundle.main.object(forInfoDictionaryKey: "PulseTestRenderDirectory") as? String,
               !folder.isEmpty, let rep = host.bitmapImageRepForCachingDisplay(in: host.bounds) {
                try FileManager.default.createDirectory(atPath: folder, withIntermediateDirectories: true)
                host.cacheDisplay(in: host.bounds, to: rep)
                try rep.representation(using: .png, properties: [:])?.write(to: URL(fileURLWithPath: folder).appendingPathComponent("automation-groups-\(name).png"))
            }
            return (ids(host), find(host, "automation-section")?.frame.height ?? 0)
        }
        var (anchors, height) = try await render(groupedAutomationFixture(), "default")
        XCTAssertTrue(anchors.isSuperset(of: ["automation-summary", "automation-group-content",
            "automation-group-patrol", "automation-group-reports", "automation-group-inactive", "automation-group-ungrouped"]))
        XCTAssertFalse(anchors.contains { $0.hasPrefix("automation-row-") }, "groups start folded")
        XCTAssertFalse(anchors.contains("automation-columns"), "no column heads above folded groups")
        XCTAssertFalse(anchors.contains("automation-history") || anchors.contains("automation-gaps"),
                       "no history or gap list under the groups")
        XCTAssertLessThan(height, 580, "the folded card fits the panel")
        box.value.expandedGroups = ["content", "inactive"]; box.value.expandedTasks = ["morning-news", "s1-daily"]
        var refreshed = groupedAutomationFixture()
        if case var .rows(rows) = refreshed[0].value {
            rows[0]["status"] = .string("已送达"); rows[0]["source_at"] = .string("2026-09-18T00:05:00Z")
            refreshed = [Metric(id: "automation.tasks", capabilityID: "automation.service_results", status: .available,
                                value: .rows(rows), unit: "tasks", window: "current", quality: .descriptive, scope: "test")]
        }
        (anchors, height) = try await render(refreshed, "refreshed")
        XCTAssertTrue(anchors.isSuperset(of: ["automation-columns", "automation-row-morning-news", "automation-row-s1-daily",
            "automation-detail-morning-news", "automation-detail-s1-daily"]), "opened groups and rows stay open after a refresh")
        XCTAssertFalse(anchors.contains("automation-row-s3-weekly"), "a group left folded stays folded after a refresh")
        XCTAssertTrue(anchors.contains("automation-group-reports"))
    }
    @MainActor
    func testOikosInsertedBetweenSummaryAndQuotaRowsAndInitiallyCollapsed() async throws {
        let doc=try document()
        for expanded in [false,true] {
            let host=NSHostingView(rootView:ScrollView {
                CostDashboardView(document:doc,now:doc.generatedAt,initialOikosExpanded:expanded).padding(14)
            }.frame(width:420,height:580))
            let window=NSWindow(contentRect:NSRect(x:0,y:0,width:420,height:580),styleMask:[.titled],backing:.buffered,defer:false)
            window.contentView=host;window.orderFront(nil)
            defer { window.orderOut(nil) }
            try await Task.sleep(nanoseconds:150_000_000);host.layoutSubtreeIfNeeded()
            func find(_ view:NSView,_ id:String)->NSView? {
                if view.identifier?.rawValue==id { return view }
                return view.subviews.compactMap { find($0,id) }.first
            }
            let summary=try XCTUnwrap(find(host,"dashboard-platform-state"))
            let oikos=try XCTUnwrap(find(host,"oikos-overview"))
            let quota=try XCTUnwrap(find(host,"dashboard-codex-quota"))
            let ys=[summary,oikos,quota].map { $0.convert($0.bounds,to:host).midY }
            XCTAssertTrue((ys[0]<ys[1] && ys[1]<ys[2]) || (ys[0]>ys[1] && ys[1]>ys[2]))
            XCTAssertEqual(find(host,"oikos-resource-details") != nil,expanded)
            XCTAssertEqual(host.fittingSize.width,420,accuracy:1)
        }
    }
}


extension CostDashboardTests {
    func testPresentationKeepsSubcentAndUnknownSeparateFromZero() {
        XCTAssertEqual(StatsFormat.usdDecimal(Decimal.zero), "$0.00")
        XCTAssertEqual(StatsFormat.usdDecimal(Decimal(string: "0.0000001")), "<$0.01")
        XCTAssertEqual(StatsFormat.usdDecimal(Decimal(string: "0.01")), "$0.01")
        XCTAssertEqual(StatsFormat.usdDecimal(nil), "未知")
        for status in ["unknown", "unavailable", "future-state"] {
            let source = CostSourceDetail(label: "fixture", kind: "native", status: status, reason: nil,
                filesSeen: 0, filesRead: 0, filesInvalid: 0, excludedDirectories: 0, latestUsageAt: nil, errors: [:], sourceRef: "ref")
            XCTAssertEqual(source.readStatusText, "读取情况待核验")
        }
    }

    @MainActor
    func testEveryNativeColumnIsVerticallyCenteredAfterReuseAndResize() async throws {
        let replay = try XCTUnwrap(replays()["outcome-dashboard"])
        let rows = try XCTUnwrap(replay.document.activityView(period: .today, at: replay.document.generatedAt)).presentationRows
        let grid = CostGridContainer(frame: NSRect(x: 0, y: 0, width: 760, height: 350))
        let controller = CostActivityTable.Coordinator(preferences: nil)
        controller.connect(grid); controller.update(rows, scope: "today")
        let window = NSWindow(contentRect: grid.frame, styleMask: [.titled], backing: .buffered, defer: false)
        window.contentView = grid; window.orderFront(nil); defer { window.orderOut(nil) }
        try await Task.sleep(nanoseconds: 150_000_000)
        for height in [CGFloat(28), 34, 46] {
            grid.table.rowHeight = height
            grid.table.reloadData(); grid.layoutSubtreeIfNeeded()
            // Only columns the table shows: an unavailable dimension (e.g. tenant) stays hidden and has no cell.
            let shown = grid.table.tableColumns.enumerated().compactMap { offset, tableColumn -> (Int, CostTableColumn)? in
                guard !tableColumn.isHidden, let column = CostTableColumn(rawValue: tableColumn.identifier.rawValue) else { return nil }
                return (offset, column)
            }
            XCTAssertFalse(shown.isEmpty)
            for (index, column) in shown {
                grid.table.scrollColumnToVisible(index)
                grid.layoutSubtreeIfNeeded()
                let cell = try XCTUnwrap(grid.table.view(atColumn: index, row: 0, makeIfNecessary: true))
                cell.layoutSubtreeIfNeeded()
                let label: NSTextField
                if column == .agent { label = try XCTUnwrap((cell as? CostAgentCell)?.label) }
                else { label = try XCTUnwrap((cell as? CostTextCell)?.label) }
                XCTAssertFalse(label.stringValue.isEmpty)
                XCTAssertEqual(label.frame.midY, cell.bounds.midY, accuracy: 0.5, "column \(index)")
                XCTAssertEqual(label.frame.height, 18, accuracy: 0.5)
                XCTAssertGreaterThan(label.frame.width, 0)
                XCTAssertTrue(label.isSelectable)
                if column != .agent { XCTAssertEqual(label.alignment, [.outcome,.amount].contains(column) ? .right : .left) }
            }
        }
        XCTAssertFalse(grid.table.gridStyleMask.contains(.solidVerticalGridLineMask))
        let scroll = try XCTUnwrap(grid.table.enclosingScrollView)
        XCTAssertTrue(scroll.autohidesScrollers)
        XCTAssertLessThanOrEqual(grid.table.rect(ofColumn: 3).maxX, 760)
        let first = try XCTUnwrap(controller.visible.first)
        controller.select(first)
        let selected = controller.selectedID
        controller.update(rows, scope: "today")
        XCTAssertEqual(controller.selectedID, selected)
        XCTAssertEqual(grid.table.selectedRowIndexes.count, 1)
        controller.selection.filters[.agent] = "no-such-agent"
        controller.refresh()
        XCTAssertTrue(controller.visible.isEmpty)
        XCTAssertNil(controller.selectedID)
        controller.clearFilters()
        XCTAssertEqual(controller.visible.count, CostTableSelection().rows(rows).count)
    }

    @MainActor
    func testAllCardsAndDetailsHaveOneNarrowReadingGridInBothAppearances() async throws {
        let replay = try XCTUnwrap(replays()["outcome-dashboard"])
        let doc = replay.document
        let now = OikosNode.date("2026-09-18T00:10:00Z")!
        let tasks = AutomationTasksViewModel(metrics: SnapshotMetrics(automationFixture()), now: now)
        for dark in [false, true] {
            for expanded in [false, true] {
                let content = ScrollView {
                    VStack(alignment: .leading, spacing: 12) {
                        CostDashboardView(document: doc, now: doc.generatedAt,
                            initialQuotaExpanded: expanded,
                            tablePreferences: nil)
                        AutomationTasksSection(model: tasks, initiallyExpanded: expanded ? ["daily-companion"] : [],
                                               expandedGroups: ["ungrouped"])
                    }.padding(14)
                }.frame(width: 420, height: 580)
                    .background(Color(nsColor: .windowBackgroundColor))
                    .environment(\.colorScheme, dark ? .dark : .light)
                let host = NSHostingView(rootView: content)
                let window = NSWindow(contentRect: NSRect(x:0,y:0,width:420,height:580), styleMask:[.titled],backing:.buffered,defer:false)
                window.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
                window.contentView=host; window.orderFront(nil); defer { window.orderOut(nil) }
                try await Task.sleep(nanoseconds:200_000_000);host.layoutSubtreeIfNeeded()
                func find(_ view:NSView,_ id:String)->NSView? {
                    if view.identifier?.rawValue == id { return view }
                    return view.subviews.compactMap { find($0,id) }.first
                }
                let dashboard=try XCTUnwrap(find(host,"stats-card-dashboard"))
                let cost=try XCTUnwrap(find(host,"stats-card-cost"))
                let automation=try XCTUnwrap(find(host,"automation-section"))
                let boxes=[dashboard,cost,automation].map { $0.convert($0.bounds,to:host) }
                for rect in boxes {
                    XCTAssertEqual(rect.minX,14,accuracy:1)
                    XCTAssertEqual(rect.width,392,accuracy:1)
                }
                XCTAssertNil(find(host,"cost-statistics-detail"), "Statistics live in the full window")
                if expanded {
                    let detail=try XCTUnwrap(find(host,"automation-detail-daily-companion"))
                    let row=try XCTUnwrap(find(host,"automation-row-daily-companion"))
                    XCTAssertEqual(detail.convert(detail.bounds,to:host).minX,row.convert(row.bounds,to:host).minX+16,accuracy:1)
                }
                XCTAssertEqual(host.fittingSize.width,420,accuracy:1)
                if let folder=Bundle.main.object(forInfoDictionaryKey:"PulseTestRenderDirectory") as? String, !folder.isEmpty {
                    func capture(_ suffix:String) throws {
                        guard let rep=host.bitmapImageRepForCachingDisplay(in:host.bounds) else { return XCTFail("no native render") }
                        host.cacheDisplay(in:host.bounds,to:rep)
                        try rep.representation(using:.png,properties:[:])?.write(to:URL(fileURLWithPath:folder)
                            .appendingPathComponent("polish-\(dark ? "dark" : "light")-\(expanded ? "expanded" : "folded")-\(suffix).png"))
                    }
                    try capture("top")
                    automation.scrollToVisible(automation.bounds)
                    host.layoutSubtreeIfNeeded(); try await Task.sleep(nanoseconds:150_000_000)
                    try capture("tasks")
                }
            }
        }
    }
}



extension CostDashboardTests {
    func testAbsentSourceDetailsDoNotClaimThereAreZeroSources() throws {
        let doc = try document()
        var usage = try XCTUnwrap(doc.views.first).summary.usage
        // F8 (walkthrough 12-03): no source detail and no paused node: no group with a lone sentence.
        usage.sourceDetails = nil
        XCTAssertNil(usage.sourceDetailsTitle())
        usage.sourceDetails = []
        XCTAssertNil(usage.sourceDetailsTitle())
        // A paused node is still listed.
        XCTAssertEqual(usage.sourceDetailsTitle(pausedPeers: 1), "数据源")
        usage.sourceDetails = [CostSourceDetail(label: "fixture", kind: "native", status: "unknown", reason: nil,
            filesSeen: 0, filesRead: 0, filesInvalid: 0, excludedDirectories: 0, latestUsageAt: nil, errors: [:], sourceRef: "ref")]
        XCTAssertEqual(usage.sourceDetailsTitle(), "数据源 · 1 项")
        XCTAssertEqual(usage.sourceDetails?.first?.readStatusText, "读取情况待核验")
    }
}


extension CostDashboardTests {
    @MainActor
    func testCurrentOperationIsIndependentOfReportingPeriodAndAuthority() throws {
        let now = Date()
        func context(_ health: RuntimeHealth, at: Date?, incidents: [Incident] = [], runtime: [Date?]? = nil) -> DashboardStatusContext {
            DashboardStatusContext(authority: GlobalAuthorityViewModel(projection: nil),
                relay: RelayViewModel(metrics: SnapshotMetrics([]), hasSnapshot: true, at: now),
                harness: HarnessViewModel(metrics: SnapshotMetrics([]), hasSnapshot: true),
                health: health, incidents: incidents, observedAt: at, runtimeObservations: runtime ?? [at])
        }
        let current = try currentOikosResources(now: now)
        let browser = CostBrowserState()
        for period in CostPeriod.allCases {
            browser.period = period
            let status = context(.ok, at: now).currentStatus(now: now, resources: current)
            XCTAssertEqual(status.value,"正常"); XCTAssertEqual(status.lamp,.green)
        }
        for health in [RuntimeHealth.unknown, .stale] {
            XCTAssertNotEqual(context(health,at:now).currentStatus(now:now,resources:current).lamp,.green)
        }
        // Only an expired reading is 待更新; a missing or future-timed one cannot confirm anything.
        XCTAssertEqual(context(.ok,at:now.addingTimeInterval(-2700)).currentStatus(now:now,resources:current).value,"待更新")
        XCTAssertTrue(context(.ok,at:now.addingTimeInterval(1)).currentStatus(now:now,resources:current) == ("无法确认", "运行报告时间异常", .gray))
        XCTAssertTrue(context(.ok,at:nil).currentStatus(now:now,resources:current) == ("无法确认", "运行证据读不到", .gray))
        XCTAssertEqual(context(.critical,at:now).currentStatus(now:now,resources:current).lamp,.red)
        XCTAssertEqual(context(.warning,at:now).currentStatus(now:now,resources:current).lamp,.amber)
        // One word per lamp; the note names the source instead of repeating the value.
        XCTAssertEqual(context(.critical,at:now).currentStatus(now:now,resources:current).value,"有异常")
        XCTAssertEqual(context(.warning,at:now).currentStatus(now:now,resources:current).value,"需关注")
        XCTAssertEqual(context(.warning,at:now).currentStatus(now:now,resources:current).note,"运行监测")
        XCTAssertEqual(context(.unknown,at:now).currentStatus(now:now,resources:current).value,"无法确认")
        XCTAssertEqual(context(.ok,at:now.addingTimeInterval(-2700)).currentStatus(now:now,resources:current).note,"运行读数已过期")
        let missing = OikosPlatformViewModel(metrics: SnapshotMetrics([]), now: now)
        XCTAssertNotEqual(context(.ok,at:now).currentStatus(now:now,resources:missing).lamp,.green)
        XCTAssertTrue(context(.ok,at:now).currentStatus(now:now,resources:missing) == ("无法确认", "资源读数缺失", .gray),
                      "missing resource evidence is not 已过期")
        // Expired before publication: the publisher withholds the rows but says stale.
        let withheld = OikosPlatformViewModel(metrics: SnapshotMetrics([]), now: now, sourceVerdict: "stale")
        XCTAssertTrue(context(.ok,at:now).currentStatus(now:now,resources:withheld) == ("待更新", "资源读数已过期", .gray))
        // Withheld for a future clock or a broken contract is not 资源读数缺失.
        for (verdict, note) in [("time_anomaly", "资源报告时间异常"), ("incomplete", "资源读数不完整"), ("unavailable", "资源读数缺失")] {
            let model = OikosPlatformViewModel(metrics: SnapshotMetrics([]), now: now, sourceVerdict: verdict)
            XCTAssertTrue(context(.ok,at:now).currentStatus(now:now,resources:model) == ("无法确认", note, .gray), verdict)
        }
        func event(_ state: String) throws -> Incident {
            var object: [String:Any] = ["incidentKey":"example", "episodeID":"example-1", "state":state,
                "severity":"warning", "capabilityID":"runtime", "scope":"test", "title":"observed", "whatHappened":"test",
                "impact":"test", "suggestedAction":"test", "openedAt":now.addingTimeInterval(-3600).timeIntervalSinceReferenceDate,
                "updatedAt":now.timeIntervalSinceReferenceDate, "occurrenceCount":1,"reopenCount":0,
                "evidence":["failure"],"recoveryEvidence":state == "resolved" ? ["success"] : []]
            if state == "resolved" { object["resolvedAt"] = now.addingTimeInterval(-1).timeIntervalSinceReferenceDate }
            return try JSONDecoder().decode(Incident.self,from:JSONSerialization.data(withJSONObject:object))
        }
        XCTAssertEqual(context(.ok,at:now,incidents:[try event("resolved")]).currentStatus(now:now,resources:current).value,"正常")
        XCTAssertEqual(context(.ok,at:now,incidents:[try event("open")]).currentStatus(now:now,resources:current).lamp,.amber)
        // 正常 needs every runtime reading present and no later than the snapshot; the snapshot time never stands in.
        let snapshot = now.addingTimeInterval(-60)
        let unreadable = ("无法确认", "运行证据读不到", StatusLamp.gray), future = ("无法确认", "运行报告时间异常", StatusLamp.gray)
        for (runtime, expected, label) in [
            ([nil], unreadable, "missing"), ([], unreadable, "none reported"),
            ([snapshot.addingTimeInterval(-30), nil], unreadable, "one valid, one missing"),
            ([snapshot.addingTimeInterval(60)], future, "after the snapshot"),
            ([snapshot.addingTimeInterval(-30), now.addingTimeInterval(60)], future, "one valid, one in the future"),
            ([snapshot.addingTimeInterval(-2700)], ("待更新", "运行读数已过期", StatusLamp.gray), "oldest reading expired"),
        ] as [([Date?], (String, String, StatusLamp), String)] {
            XCTAssertTrue(context(.ok, at: snapshot, runtime: runtime).currentStatus(now: now, resources: current) == expected, label)
        }
        // Without resource readings there is no 正常 either.
        XCTAssertTrue(context(.ok, at: snapshot).currentStatus(now: now, resources: missing) == ("无法确认", "资源读数缺失", .gray))
        // Gaps and bad times come before expiry: an expired runtime reading next to missing, mistimed or
        // incomplete resources is 无法确认 about the resources, not 待更新.
        let old = now.addingTimeInterval(-46 * 60)
        for (verdict, note) in [("unavailable", "资源读数缺失"), ("time_anomaly", "资源报告时间异常"), ("incomplete", "资源读数不完整")] {
            let model = OikosPlatformViewModel(metrics: SnapshotMetrics([]), now: now, sourceVerdict: verdict)
            XCTAssertTrue(context(.ok, at: old).currentStatus(now: now, resources: model) == ("无法确认", note, .gray), verdict)
            XCTAssertTrue(context(.stale, at: snapshot).currentStatus(now: now, resources: model) == ("无法确认", note, .gray), verdict)
            XCTAssertTrue(context(.ok, at: snapshot, runtime: [old]).currentStatus(now: now, resources: model) == ("无法确认", note, .gray), verdict)
        }
        // Expired runtime with a missing runtime reading is still 无法确认; both complete but old is 待更新.
        XCTAssertTrue(context(.ok, at: old, runtime: [nil]).currentStatus(now: now, resources: current) == unreadable)
        XCTAssertTrue(context(.ok, at: old).currentStatus(now: now, resources: withheld) == ("待更新", "运行读数已过期", .gray))
        XCTAssertTrue(context(.ok, at: snapshot).currentStatus(now: now, resources: withheld) == ("待更新", "资源读数已过期", .gray))
    }

    /// The platform tile names the untrustworthy boards only while the WI ledger read failed, is stale or incomplete.
    func testWorkItemFactsWarningAppearsOnlyWithoutACurrentValidatedLedgerRead() {
        let now = Date()
        func projection(status: String, materialized: Int) -> GlobalAuthorityProjection {
            GlobalAuthorityProjection(schemaVersion: "pulse_stats_global_read_model/v1", status: status, scope: "global",
                authorityRevision: nil, requiredEndpointCount: 4, materializedEndpointCount: materialized,
                materializationDigest: nil, freshness: "fresh", degradedReasons: [])
        }
        func warning(_ projection: GlobalAuthorityProjection?, at observed: Date?) -> String? {
            DashboardStatusContext(authority: GlobalAuthorityViewModel(projection: projection),
                relay: RelayViewModel(metrics: SnapshotMetrics([]), hasSnapshot: true, at: now),
                harness: HarnessViewModel(metrics: SnapshotMetrics([]), hasSnapshot: true),
                health: .ok, incidents: [], observedAt: observed, runtimeObservations: [observed]).workItemFactsWarning(now: now)
        }
        XCTAssertNil(warning(projection(status: "validated", materialized: 4), at: now))
        for (label, value, observed) in [
            ("export failed", nil, now),
            ("incomplete", projection(status: "partial", materialized: 3), now),
            ("stale snapshot", projection(status: "validated", materialized: 4), now.addingTimeInterval(-2700)),
        ] as [(String, GlobalAuthorityProjection?, Date?)] {
            XCTAssertEqual(warning(value, at: observed), "WI 账本读数不可信：在办、要你出手、WI 数暂不准", label)
        }
    }

    @MainActor
    func testPreviewAndFullWindowShareSelectionAndNeverFetchOnOpen() async throws {
        let replay=try XCTUnwrap(replays()["activity-many"])
        let transport=CostCountingTransport(payload:replay.payload)
        let sampledAt=replay.document.generatedAt
        let store=SnapshotStore(transport:transport,cache:MemorySnapshotCache(),now:{sampledAt})
        await store.refresh()
        let browser=CostBrowserState(period:.week)
        let rows=try XCTUnwrap(replay.document.activityView(period:.week,at:replay.document.generatedAt)).presentationRows
        let host=NSHostingView(rootView:ScrollView {
            CostDashboardView(document:replay.document,now:replay.document.generatedAt,tablePreferences:nil,
                browser:browser,onOpenDetails:{browser.openDetails(store:store,preferences:nil)}).padding(14)
        }.frame(width:420,height:580))
        let previewWindow=NSWindow(contentRect:NSRect(x:0,y:0,width:420,height:580),styleMask:[.titled],backing:.buffered,defer:false)
        previewWindow.contentView=host;previewWindow.orderFront(nil)
        defer { previewWindow.orderOut(nil);browser.window?.close() }
        try await Task.sleep(nanoseconds:100_000_000);host.layoutSubtreeIfNeeded()
        func ids(_ v:NSView)->[String] { [v.identifier?.rawValue].compactMap{$0}+v.subviews.flatMap(ids) }
        func grid(_ v:NSView)->CostGridContainer? { (v as? CostGridContainer) ?? v.subviews.compactMap(grid).first }
        XCTAssertNil(grid(host))
        let agentRows=CostAgentSummary.summaries(CostTableSelection().rows(rows)).count
        XCTAssertEqual(ids(host).filter{$0.hasPrefix("cost-agent-row-")}.count,agentRows)
        let selected=try XCTUnwrap(browser.selection.rows(rows).first)
        browser.select(selected)
        browser.openDetails(store:store,preferences:nil)
        let window=try XCTUnwrap(browser.window);let full=try XCTUnwrap(window.contentView)
        try await Task.sleep(nanoseconds:120_000_000);full.layoutSubtreeIfNeeded()
        let table=try XCTUnwrap(grid(full));let coordinator=try XCTUnwrap(table.table.dataSource as? CostActivityTable.Coordinator)
        XCTAssertEqual(coordinator.selectedID,selected.id)
        XCTAssertEqual(coordinator.source,rows)
        XCTAssertEqual(table.table.numberOfColumns,9)
        coordinator.selection.filters[.agent]="no-match";coordinator.onQueryChange?(coordinator.selection);coordinator.refresh()
        try await Task.sleep(nanoseconds:100_000_000)
        XCTAssertEqual(browser.selection.filters[.agent],"no-match")
        XCTAssertNil(browser.selectedRowID)
        // The card keeps every Agent; its entry counts the filtered full table.
        XCTAssertEqual(ids(host).filter{$0.hasPrefix("cost-agent-row-")}.count,agentRows)
        coordinator.clearFilters()
        browser.select(selected)
        try await Task.sleep(nanoseconds:100_000_000);full.layoutSubtreeIfNeeded()
        if let folder=Bundle.main.object(forInfoDictionaryKey:"PulseTestRenderDirectory") as? String,!folder.isEmpty,
           let image=full.bitmapImageRepForCachingDisplay(in:full.bounds) {
            full.cacheDisplay(in:full.bounds,to:image)
            try image.representation(using:.png,properties:[:])?.write(to:URL(fileURLWithPath:folder).appendingPathComponent("full-details-window.png"))
        }
        window.close();browser.openDetails(store:store,preferences:nil)
        XCTAssertTrue(browser.window === window,"Reuse one window, not a new data source per click")
        browser.period = .today
        XCTAssertTrue(browser.selection.filters.isEmpty);XCTAssertNil(browser.selectedRowID)
        let fetches=await transport.calls
        XCTAssertEqual(fetches,1,"Opening/reopening the detail window must not fetch or reprice")
        XCTAssertEqual(store.snapshot?.costDashboard,replay.document)
    }

    @MainActor
    func testNativeBodyCannotPaintOverHeaderAcrossCombinedInteractions() async throws {
        let replay=try XCTUnwrap(replays()["activity-many"])
        let base=try XCTUnwrap(replay.document.activityView(period:.week,at:replay.document.generatedAt)?.presentationRows.first)
        let rows=(0..<80).map { i -> CostQueryGroup in
            var key=base.key;key["wi"]="wi_20260918_\(String(format:"%03d",i))"
            return CostQueryGroup(key:key,cost:base.cost,usage:base.usage)
        }
        for dark in [false,true] {
            let grid=CostGridContainer(frame:NSRect(x:0,y:0,width:980,height:500))
            let coordinator=CostActivityTable.Coordinator(preferences:nil);coordinator.connect(grid);coordinator.update(rows,scope:"all")
            let window=NSWindow(contentRect:grid.frame,styleMask:[.titled,.resizable],backing:.buffered,defer:false)
            window.appearance=NSAppearance(named:dark ? .darkAqua : .aqua);window.contentView=grid;window.orderFront(nil)
            defer {window.orderOut(nil)}
            try await Task.sleep(nanoseconds:100_000_000);grid.layoutSubtreeIfNeeded()
            let scroll=try XCTUnwrap(grid.table.enclosingScrollView)
            XCTAssertTrue(scroll.contentView.clipsToBounds)
            XCTAssertTrue(grid.filters.isOpaque);XCTAssertTrue(grid.filters.clipsToBounds)
            func headerImage() throws -> Data {
                grid.layoutSubtreeIfNeeded();grid.displayIfNeeded()
                let image=try XCTUnwrap(grid.bitmapImageRepForCachingDisplay(in:grid.bounds))
                grid.cacheDisplay(in:grid.bounds,to:image)
                let rect=grid.headerClip.convert(grid.headerClip.bounds,to:grid)
                let sx=CGFloat(image.pixelsWide)/grid.bounds.width, sy=CGFloat(image.pixelsHigh)/grid.bounds.height
                let crop=CGRect(x:rect.minX*sx,y:(grid.bounds.height-rect.maxY)*sy,width:rect.width*sx,height:rect.height*sy).integral
                let cg=try XCTUnwrap(image.cgImage?.cropping(to:crop))
                return try XCTUnwrap(NSBitmapImageRep(cgImage:cg).representation(using:.png,properties:[:]))
            }
            var selectedIndex = 0
            for width in [CGFloat(760),1000] {
                window.setContentSize(NSSize(width:width,height:500))
                for filters in [false,true,false] {
                    grid.setFiltersVisible(filters);grid.layoutSubtreeIfNeeded()
                    try await Task.sleep(nanoseconds:100_000_000)
                    grid.layoutSubtreeIfNeeded()
                    let header=grid.headerClip.convert(grid.headerClip.bounds,to:grid)
                    let body=scroll.contentView.convert(scroll.contentView.bounds,to:grid)
                    XCTAssertFalse(header.insetBy(dx:1,dy:1).intersects(body),"Header and body occupy disjoint viewports")
                    // Do not reset x here: scrollColumnToVisible(0) may retain
                    // a native inset. Vertical-only motion must keep that x.
                    let before=try headerImage()
                    for y in [CGFloat(80),800,2000,0] {
                        let clip=scroll.contentView
                        clip.scroll(to:clip.constrainBoundsRect(NSRect(origin:NSPoint(x:clip.bounds.minX,y:y),size:clip.bounds.size)).origin)
                        scroll.reflectScrolledClipView(clip);grid.layoutSubtreeIfNeeded()
                        let after = try headerImage()
                        if after != before, let folder=Bundle.main.object(forInfoDictionaryKey:"PulseTestRenderDirectory") as? String,!folder.isEmpty {
                            let name="header-\(dark ? "dark" : "light")-\(Int(width))-\(filters)-\(Int(y))"
                            try before.write(to:URL(fileURLWithPath:folder).appendingPathComponent(name+"-before.png"))
                            try after.write(to:URL(fileURLWithPath:folder).appendingPathComponent(name+"-after.png"))
                        }
                        XCTAssertEqual(after,before,"Body repaint must not leak into the visible header viewport")
                    }
                    grid.table.tableColumns[1].width=900
                    grid.table.scrollColumnToVisible(7);grid.layoutSubtreeIfNeeded()
                    let headerClip=try XCTUnwrap(grid.filters.superview as? NSClipView)
                    XCTAssertEqual(headerClip.bounds.minX,scroll.contentView.bounds.minX,accuracy:1)
                    let chosen = coordinator.visible[selectedIndex % coordinator.visible.count]; selectedIndex += 1
                    coordinator.select(chosen);coordinator.update(rows,scope:"all")
                    XCTAssertEqual(coordinator.selectedID,chosen.id)
                    grid.table.tableColumns[1].width=130
                    grid.table.scrollColumnToVisible(0);grid.layoutSubtreeIfNeeded()
                }
            }
            if let folder=Bundle.main.object(forInfoDictionaryKey:"PulseTestRenderDirectory") as? String,!folder.isEmpty,
               let image=grid.bitmapImageRepForCachingDisplay(in:grid.bounds) {
                grid.cacheDisplay(in:grid.bounds,to:image)
                try image.representation(using:.png,properties:[:])?.write(to:URL(fileURLWithPath:folder).appendingPathComponent("full-window-scroll-\(dark ? "dark" : "light").png"))
            }
        }
    }
}

private actor CostCountingTransport: SnapshotTransport {
    let payload:Data
    private(set) var calls=0
    init(payload:Data){self.payload=payload}
    func fetch() async throws -> Data {calls+=1;return payload}
}


extension CostDashboardTests {
    @MainActor
    func testDetachedHeaderStillHandlesActualMouseSortingAndColumnDrag() async throws {
        let doc=try XCTUnwrap(replays()["activity-today"]?.document)
        let rows=try XCTUnwrap(doc.activityView(period:.week,at:doc.generatedAt)).presentationRows
        let grid=CostGridContainer(frame:NSRect(x:0,y:0,width:940,height:400))
        let controller=CostActivityTable.Coordinator(preferences:nil);controller.connect(grid);controller.update(rows,scope:"week")
        grid.setFiltersVisible(false)
        let window=NSWindow(contentRect:grid.frame,styleMask:[.titled,.resizable],backing:.buffered,defer:false)
        window.contentView=grid;window.makeKeyAndOrderFront(nil);defer {window.orderOut(nil)}
        try await Task.sleep(nanoseconds:100_000_000);grid.layoutSubtreeIfNeeded()
        func event(_ type:NSEvent.EventType,_ point:NSPoint) throws -> NSEvent {
            try XCTUnwrap(NSEvent.mouseEvent(with:type,location:grid.filters.convert(point,to:nil),modifierFlags:[],
                timestamp:ProcessInfo.processInfo.systemUptime,windowNumber:window.windowNumber,context:nil,
                eventNumber:0,clickCount:1,pressure:type == .leftMouseUp ? 0 : 1))
        }
        let agentIndex = try XCTUnwrap(CostTableColumn.allCases.firstIndex(of: .agent))
        let first=grid.filters.headerRect(ofColumn:agentIndex)
        let centre=NSPoint(x:first.midX,y:10)
        NSApp.postEvent(try event(.leftMouseUp,centre),atStart:false)
        grid.filters.mouseDown(with:try event(.leftMouseDown,centre))
        XCTAssertEqual(controller.selection.sortColumn,.agent,"User clicking the detached heading still sorts the original table")
        let column=grid.table.tableColumns[1];let old=column.width
        let edge=NSPoint(x:grid.filters.headerRect(ofColumn:1).maxX-1,y:10)
        let dragged=NSPoint(x:edge.x+70,y:edge.y)
        NSApp.postEvent(try event(.leftMouseDragged,dragged),atStart:false)
        NSApp.postEvent(try event(.leftMouseUp,dragged),atStart:false)
        grid.filters.mouseDown(with:try event(.leftMouseDown,edge))
        grid.layoutSubtreeIfNeeded()
        XCTAssertGreaterThan(column.width,old+30,"Native edge dragging must resize, not just programmatic column assignment")
        XCTAssertFalse(grid.headerClip.frame.intersects(try XCTUnwrap(grid.table.enclosingScrollView).frame))
    }
}


extension CostDashboardTests {
    @MainActor
    func testStackedNativeMenuPreservesQuotaAndFitsBothAppearances() async throws {
        for dark in [false,true] {
            let sample = try SnapshotDecoder().decode(try fixtureData("live-v2a"))
            let model=MenuBarViewModel(metrics:SnapshotMetrics(sample),alertTiers:AlertTiers(act:12,watch:0,done:0),hasSnapshot:true,
                presentation:StatusPresentation(runtimeHealth:.ok,coverage:.unknown),requestSourceCurrent:true)
            XCTAssertEqual(model.menuQuotaText,"98%")
            XCTAssertEqual(model.menuWIText,"12")
            XCTAssertTrue(model.menuAccessibilityLabel.contains("要你出手 12 项"))
            let native = MenuBarArtwork.image(for: model)
            XCTAssertTrue(native.isTemplate)
            XCTAssertEqual(native.size.height,22)
            let item = NSStatusBar.system.statusItem(withLength: native.size.width)
            defer { NSStatusBar.system.removeStatusItem(item) }
            let button = try XCTUnwrap(item.button)
            button.image = native
            button.imagePosition = .imageOnly
            button.layoutSubtreeIfNeeded()
            XCTAssertEqual(button.image?.size.height,22)
            XCTAssertGreaterThanOrEqual(button.bounds.height,22)
            XCTAssertGreaterThanOrEqual(button.bounds.width,native.size.width)
            XCTAssertTrue(model.menuAccessibilityLabel.contains("98%"))
            let host=NSHostingView(rootView:PulseMenuBarLabel(model:model).padding(4)
                .background(Color(nsColor:.windowBackgroundColor)).environment(\.colorScheme,dark ? .dark : .light))
            let window=NSWindow(contentRect:NSRect(x:0,y:0,width:180,height:30),styleMask:[.borderless],backing:.buffered,defer:false)
            window.appearance=NSAppearance(named:dark ? .darkAqua : .aqua)
            window.contentView=host;window.orderFront(nil);defer { window.orderOut(nil) }
            try await Task.sleep(nanoseconds:100_000_000);host.layoutSubtreeIfNeeded()
            XCTAssertLessThanOrEqual(host.fittingSize.width,180)
            XCTAssertLessThanOrEqual(host.fittingSize.height,32)
            if let folder=Bundle.main.object(forInfoDictionaryKey:"PulseTestRenderDirectory") as? String,!folder.isEmpty,
               let rep=host.bitmapImageRepForCachingDisplay(in:host.bounds) {
                try FileManager.default.createDirectory(atPath:folder,withIntermediateDirectories:true)
                host.cacheDisplay(in:host.bounds,to:rep)
                try rep.representation(using:.png,properties:[:])?.write(to:URL(fileURLWithPath:folder)
                    .appendingPathComponent("menu-stacked-\(dark ? "dark" : "light").png"))
            }
        }
    }
}


extension CostDashboardTests {
    func testBoundedUnpricedEvidenceKeepsActualCountAndRejectsBadCounts() throws {
        let samples: [[String: Any]] = (0..<2).map { ["fact_ref": "ccf1_" + String(repeating: "a", count: 63) + String($0), "reason": "missing_or_invalid_price"] }
        var object: [String: Any] = ["machine_cash_usd": NSNull(), "partial_machine_cash_usd": "1",
            "cash_basis": "openrouter_standard_token_cash", "reasons": ["incomplete_price_or_quantity"],
            "unpriced": samples, "unpriced_count": 1500,
            "unpriced_reason_counts": ["missing_or_invalid_price": 1500],
            "unpriced_sha256": String(repeating: "b", count: 64)]
        func decode(_ value: [String: Any]) throws -> QueryMachineCost {
            let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
            return try decoder.decode(QueryMachineCost.self, from: JSONSerialization.data(withJSONObject: value))
        }
        let cost = try decode(object)
        XCTAssertTrue(cost.isValid); XCTAssertTrue(cost.isPartial)
        XCTAssertEqual(cost.unpricedEventCount, 1500); XCTAssertEqual(cost.unpriced.count, 2)
        object["unpriced_count"] = 2
        XCTAssertFalse(try decode(object).isValid)
        object["unpriced_count"] = 1500
        object["unpriced_reason_counts"] = ["other": 1500]
        XCTAssertFalse(try decode(object).isValid)
        for key in ["unpriced_count", "unpriced_reason_counts", "unpriced_sha256"] { object.removeValue(forKey: key) }
        let legacy = try decode(object)
        XCTAssertTrue(legacy.isValid); XCTAssertEqual(legacy.unpricedEventCount, 2)
    }
}


extension CostDashboardTests {
    private func subcallRow(total: Int = 6, subcallCount: Int = 6, childRuntime: String = "pi") -> CostQueryGroup {
        let call = CostRuntimeSubcall(parentScopeRef: "ccf1_" + String(repeating: "a", count: 64),
            childScopeRef: "ccf1_" + String(repeating: "b", count: 64),
            callRef: "ccf1_" + String(repeating: "c", count: 64), parentRuntime: "codex",
            childRuntime: childRuntime, basis: "reviewed_launch", eventCount: subcallCount,
            label: "更新 Relay 支持 gpt-6-sol")
        let calls = CostRuntimeSubcalls(eventCount: subcallCount, itemCount: 1, items: [call],
            sha256: String(repeating: "d", count: 64))
        let detail = CostActivityDetail(firstUsageAt: nil, lastUsageAt: nil, factRefs: [],
            factRefCount: 0, attributionRefs: [], attributionRefCount: 0, subcalls: calls)
        let cost = QueryMachineCost(machineCashUsd: nil, partialMachineCashUsd: "1.23456",
            cashBasis: "openrouter_standard_token_cash", reasons: ["attribution_unknown"], unpriced: [])
        return CostQueryGroup(key: ["agent":"pulse", "wi":"unassigned", "entrypoint":"codex_app",
            "node":"ownermac", "runtime":"pi", "model":"gpt-6-astra"], cost: cost,
            usage: CostGroupUsage(tokens: [:], eventCount: total, knownTotalTokens: 78913), detail: detail)
    }

    func testRuntimeSubcallLabelsPreserveJointGroupAndCost() {
        let row = subcallRow()
        XCTAssertEqual(row.subcallLabel, "子调用")
        XCTAssertEqual(CostTableColumn.entrypoint.text(row), "Codex App · 子调用")
        XCTAssertEqual(CostTableColumn.runtime.text(row), "Pi")
        XCTAssertEqual(CostTableColumn.wi.text(row), "未关联 WI")
        XCTAssertEqual(row.cost.exactAmount, "1.23456")
        XCTAssertEqual(row.detail?.subcalls?.items.first?.chain, "Codex → Pi")
        XCTAssertEqual(subcallRow(total: 9).subcallLabel, "含子调用")
        XCTAssertEqual(CostTableColumn.allCases.count, 9)
    }

    func testRuntimeSubcallInvalidCountsAndRuntimeAreNotPresentedAsKnown() {
        XCTAssertEqual(subcallRow(total: 5).subcallLabel, "子调用待核验")
        XCTAssertEqual(subcallRow(subcallCount: 0).subcallLabel, "子调用待核验")
        XCTAssertEqual(subcallRow(childRuntime: "cc").subcallLabel, "子调用待核验")
        let row = subcallRow()
        let original = CostQueryGroup(key: row.key, cost: row.cost, usage: row.usage)
        XCTAssertNil(original.subcallLabel)
        XCTAssertEqual(CostTableColumn.entrypoint.text(original), "Codex App")
        XCTAssertEqual(original.cost, row.cost)
    }

    func testRuntimeSubcallJSONRoundTripAndBoundedSummary() throws {
        let row = subcallRow()
        let encoder = JSONEncoder(); encoder.keyEncodingStrategy = .convertToSnakeCase
        let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
        let encoded = try encoder.encode(row)
        let decoded = try decoder.decode(CostQueryGroup.self, from: encoded)
        XCTAssertEqual(decoded, row)
        XCTAssertEqual(decoded.subcallLabel, "子调用")
        let call = try XCTUnwrap(row.detail?.subcalls?.items.first)
        let bounded = CostRuntimeSubcalls(eventCount: 12, itemCount: 2, items: [call],
            sha256: String(repeating: "d", count: 64))
        XCTAssertTrue(bounded.isValid(eventCount: 15, runtime: "pi"))
        let wrong = CostRuntimeSubcalls(eventCount: 6, itemCount: 2, items: [call],
            sha256: String(repeating: "d", count: 64))
        XCTAssertFalse(wrong.isValid(eventCount: 15, runtime: "pi"))
    }
}


extension CostDashboardTests {
    @MainActor
    func testSubcallBadgeUsesNativeSelectableCellAfterResize() async throws {
        let row = subcallRow(total: 9)
        let grid = CostGridContainer(frame: NSRect(x: 0, y: 0, width: 1120, height: 250))
        let controller = CostActivityTable.Coordinator(preferences: nil)
        controller.connect(grid); controller.update([row], scope: "subcall-test")
        let window = NSWindow(contentRect: grid.frame, styleMask: [.titled], backing: .buffered, defer: false)
        window.contentView = grid; window.orderFront(nil); defer { window.orderOut(nil) }
        try await Task.sleep(nanoseconds: 100_000_000)
        let index = try XCTUnwrap(CostTableColumn.allCases.firstIndex(of: .entrypoint))
        for height in [CGFloat(28), 34, 46] {
            grid.table.rowHeight = height; grid.table.reloadData(); grid.layoutSubtreeIfNeeded()
            grid.table.scrollColumnToVisible(index)
            let cell = try XCTUnwrap(grid.table.view(atColumn: index, row: 0, makeIfNecessary: true) as? CostTextCell)
            cell.layoutSubtreeIfNeeded()
            XCTAssertEqual(cell.label.stringValue, "Codex App")
            XCTAssertTrue(cell.label.isSelectable)
            XCTAssertEqual(cell.label.alignment, .left)
            XCTAssertEqual(cell.label.frame.height, 18, accuracy: 0.5)
            XCTAssertEqual(cell.label.frame.midY, cell.bounds.midY, accuracy: 0.5)
            let badge = try XCTUnwrap(cell.subviews.compactMap { $0 as? NSTextField }.first { $0 !== cell.label })
            XCTAssertEqual(badge.stringValue, "含子调用")
            XCTAssertFalse(badge.isHidden)
            XCTAssertGreaterThan(cell.label.frame.width, 0)
            XCTAssertLessThanOrEqual(cell.label.frame.maxX, badge.frame.minX)
        }
    }
}


extension CostDashboardTests {
    /// Rewrites today's activity rows of a replay without touching any other view.
    private func ccReplay(_ edit: (inout [String: Any]) -> Void) throws -> CostDashboard {
        var object = try XCTUnwrap(replays()["outcome-dashboard"]).object
        var snapshot = try XCTUnwrap(object["snapshot"] as? [String: Any])
        var dashboard = try XCTUnwrap(snapshot["cost_dashboard"] as? [String: Any])
        var views = try XCTUnwrap(dashboard["views"] as? [[String: Any]])
        let index = try XCTUnwrap(views.firstIndex { $0["dimension"] as? String == "activity" && $0["period"] as? String == "today" })
        edit(&views[index])
        dashboard["views"] = views; snapshot["cost_dashboard"] = dashboard; object["snapshot"] = snapshot
        return try CostConsumerReplay(object).document
    }

    @MainActor
    private func ccQuotaIDs(_ doc: CostDashboard?, now: Date, relay: RelayViewModel) async throws -> Set<String> {
        let context = DashboardStatusContext(authority: GlobalAuthorityViewModel(projection: nil), relay: relay,
            harness: HarnessViewModel(metrics: SnapshotMetrics([]), hasSnapshot: true), health: .ok, incidents: [], observedAt: now,
            runtimeObservations: [now])
        let view = CostDashboardView(document: doc, now: now, initialCCQuotaExpanded: true,
                                     tablePreferences: nil, statusContext: context)
        let host = NSHostingView(rootView: ScrollView { view.padding(14) }.frame(width: 420, height: 900))
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 420, height: 900), styleMask: [.titled], backing: .buffered, defer: false)
        window.contentView = host; window.orderFront(nil)
        defer { window.orderOut(nil) }
        try await Task.sleep(nanoseconds: 150_000_000); host.layoutSubtreeIfNeeded()
        func ids(_ v: NSView) -> [String] { [v.identifier?.rawValue].compactMap { $0 } + v.subviews.flatMap(ids) }
        return Set(ids(host))
    }

    func testRuntimeUsageSumsOnlyMatchingRowsAndKeepsMissingClassesUnknown() throws {
        let doc = try ccReplay { view in
            var groups = view["groups"] as! [[String: Any]]
            var key = groups[0]["key"] as! [String: String]; key["runtime"] = "cc"; groups[0]["key"] = key
            var usage = groups[0]["usage"] as! [String: Any]
            usage["tokens"] = ["uncached_input": ["known": 7, "unknown_event_count": 0],
                               "output": ["known": NSNull(), "unknown_event_count": 1]]
            groups[0]["usage"] = usage
            view["groups"] = groups
        }
        let today = try XCTUnwrap(doc.activityView(period: .today, at: doc.generatedAt))
        let cc = try XCTUnwrap(today.runtimeUsage("cc"))
        XCTAssertEqual(cc.eventCount, 1)
        XCTAssertEqual(cc.tokens["uncached_input"], CostTokenQuantity(known: 7, unknownEventCount: 0))
        XCTAssertEqual(cc.tokens["output"], CostTokenQuantity(known: nil, unknownEventCount: 1), "unknown is never zero")
        XCTAssertNil(cc.tokens["cache_read"], "classes absent from every CC row are not synthesized")
        XCTAssertEqual(cc.lastUsageAt, today.groups[0].detail?.lastUsageAt)
        XCTAssertNil(today.runtimeUsage("pi"))
        let codex = try XCTUnwrap(today.runtimeUsage("codex"))
        XCTAssertEqual(codex.eventCount, 1)
    }

    @MainActor
    func testCCQuotaTodayUsageShowsCCRowsOrTruthfulAbsence() async throws {
        let base = try XCTUnwrap(replays()["outcome-dashboard"]).document
        let now = base.generatedAt
        let fiveHour = Metric(id: MetricID.ccFiveHourUsedPercent, capabilityID: "s1.request_trace_capture", status: .available,
            value: .number(3), unit: "percent", window: "5h", quality: .validated,
            scope: "CC subscription rolling 5-hour quota", observedAt: now.addingTimeInterval(-3600))
        let relay = RelayViewModel(metrics: SnapshotMetrics([fiveHour]), hasSnapshot: true, at: now)
        XCTAssertEqual(relay.ccFiveHourUsedPercent, 3)
        let stale = RelayViewModel(metrics: SnapshotMetrics([fiveHour]), hasSnapshot: true, at: now.addingTimeInterval(5 * 3600))
        XCTAssertNil(stale.ccFiveHourUsedPercent, "a reading older than the 5-hour window is not shown")

        let withCC = try ccReplay { view in
            var groups = view["groups"] as! [[String: Any]]
            var key = groups[0]["key"] as! [String: String]; key["runtime"] = "cc"; groups[0]["key"] = key
            view["groups"] = groups
        }
        var ids = try await ccQuotaIDs(withCC, now: now, relay: relay)
        XCTAssertTrue(ids.contains("cc-quota-today-tokens"))
        XCTAssertFalse(ids.contains("cc-quota-today-none"))

        // Replay has only Codex rows and unproven coverage: no CC row is not zero usage.
        ids = try await ccQuotaIDs(base, now: now, relay: stale)
        XCTAssertTrue(ids.contains("cc-quota-today-none"))
        XCTAssertFalse(ids.contains("cc-quota-today-tokens"))
        XCTAssertFalse(ids.contains("cc-quota-today-zero"))

        let complete = try ccReplay { view in
            var summary = view["summary"] as! [String: Any]
            var usage = summary["usage"] as! [String: Any]; usage["source_coverage"] = "complete"
            summary["usage"] = usage; view["summary"] = summary
        }
        ids = try await ccQuotaIDs(complete, now: now, relay: relay)
        XCTAssertTrue(ids.contains("cc-quota-today-zero"))

        ids = try await ccQuotaIDs(nil, now: now, relay: relay)
        XCTAssertTrue(ids.contains("cc-quota-today-unavailable"))
        XCTAssertFalse(ids.contains("cc-quota-today-tokens"))
    }
}

extension CostDashboardTests {
    private func tenantReplay(_ edit: ((inout [[String: Any]]) -> Void)? = nil) throws -> CostDashboard {
        try ccReplay { view in
            var query = view["query"] as! [String: Any]
            query["group_by"] = ["tenant", "agent", "wi", "entrypoint", "node", "runtime", "model"]
            view["query"] = query
            view["population_scope"] = "all_registered_tenants"
            var groups = view["groups"] as! [[String: Any]]
            for i in groups.indices {
                var key = groups[i]["key"] as! [String: String]; key["tenant"] = "team-a"; groups[i]["key"] = key
                groups[i]["tenant"] = ["id": "team-a", "name": "Declared team A", "binding_refs": ["ccf1_" + String(repeating: "a", count: 64)]]
            }
            edit?(&groups); view["groups"] = groups
        }
    }

    func testTenantSevenDimensionAndLegacySixDimensionBothPreserveKnownCost() throws {
        let old = try XCTUnwrap(replays()["outcome-dashboard"]?.document)
        let oldView = try XCTUnwrap(old.activityView(period: .today, at: old.generatedAt))
        let new = try tenantReplay()
        let view = try XCTUnwrap(new.activityView(period: .today, at: new.generatedAt))
        XCTAssertEqual(view.query.groupBy, ["tenant", "agent", "wi", "entrypoint", "node", "runtime", "model"])
        XCTAssertEqual(view.summary, oldView.summary)
        XCTAssertEqual(view.groups.map(\.cost), oldView.groups.map(\.cost))
        XCTAssertEqual(view.groups.map(\.usage), oldView.groups.map(\.usage))
        XCTAssertTrue(view.groups.allSatisfy { CostTableColumn.tenant.text($0) == "Declared team A" })
        XCTAssertEqual(view.populationScope, "all_registered_tenants")
        XCTAssertTrue(oldView.groups.allSatisfy { CostTableColumn.tenant.text($0) == "租户未知" })
    }

    func testTenantDisplayRequiresMatchingIdentitySafeNameAndOpaqueProof() throws {
        let valid = try tenantReplay(); let base = try XCTUnwrap(valid.activityView(period: .today, at: valid.generatedAt)?.groups.first)
        for identity in [CostTenantIdentity(id: "other", name: "Declared team A", bindingRefs: ["ccf1_" + String(repeating: "a", count: 64)]),
                         CostTenantIdentity(id: "team-a", name: "raw:route", bindingRefs: ["ccf1_" + String(repeating: "a", count: 64)]),
                         CostTenantIdentity(id: "team-a", name: "Declared team A", bindingRefs: ["raw-id"]),
                         CostTenantIdentity(id: "team-a", name: "Declared team A", bindingRefs: [])] {
            var row = base; row.tenant = identity
            XCTAssertEqual(row.tenantText, "租户待核验")
            XCTAssertEqual(row.cost, base.cost)
            XCTAssertEqual(row.usage, base.usage)
        }
        let bad = try tenantReplay { rows in for i in rows.indices { rows[i]["tenant"] = ["id": 123] } }
        let badView = try XCTUnwrap(bad.activityView(period: .today, at: bad.generatedAt))
        XCTAssertTrue(badView.groups.allSatisfy { $0.tenantText == "租户待核验" })
        XCTAssertEqual(badView.summary.cost, valid.activityView(period: .today, at: valid.generatedAt)?.summary.cost)
    }

    func testTenantSourceAndRegistryConflictAreShownWithoutChangingCost() throws {
        let ref = "ccf1_" + String(repeating: "a", count: 64)
        let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
        let registered = try decoder.decode(CostTenantIdentity.self, from: Data("""
            {"id":"team-a","name":"Declared team A","binding_refs":["\(ref)"],"sources":["registry"],"registry_conflicts":[]}
            """.utf8))
        let cost = QueryMachineCost(machineCashUsd: nil, partialMachineCashUsd: "1.25",
            cashBasis: "machine_standard", reasons: [], unpriced: [])
        var row = CostQueryGroup(key: ["tenant": "team-a", "agent": "shared"], cost: cost)
        row.tenant = registered
        XCTAssertEqual(row.tenantText, "Declared team A")
        XCTAssertEqual(row.tenantSourceText, "Agent 登记")
        var conflicted = row
        conflicted.tenant = CostTenantIdentity(id: "team-a", name: "Declared team A", bindingRefs: [ref],
                                               sources: ["session"], registryConflicts: ["team-b"])
        XCTAssertEqual(conflicted.tenantText, "Declared team A（与登记冲突）")
        XCTAssertEqual(conflicted.tenantSourceText, "会话绑定；登记为 team-b")
        XCTAssertEqual(conflicted.cost, row.cost)
        var legacy = row
        legacy.tenant = CostTenantIdentity(id: "team-a", name: "Declared team A", bindingRefs: [ref])
        XCTAssertEqual(legacy.tenantText, "Declared team A")
        XCTAssertNil(legacy.tenantSourceText)
    }

    func testTenantNamesNeverCollapseSameAgentRowsOrEraseUnknown() throws {
        let doc = try tenantReplay();let first = try XCTUnwrap(doc.activityView(period: .today, at: doc.generatedAt)?.groups.first)
        var secondKey = first.key;secondKey["tenant"] = "team-b"
        var second = CostQueryGroup(key: secondKey, cost: first.cost, usage: first.usage)
        second.tenant = CostTenantIdentity(id: "team-b", name: "Declared team B", bindingRefs: ["ccf1_" + String(repeating: "b", count: 64)])
        XCTAssertNotEqual(first.id, second.id)
        XCTAssertEqual(CostTableSelection().rows([first, second]).count, 2)
        var selection = CostTableSelection(); selection.filters[.tenant] = "team B"
        XCTAssertEqual(selection.rows([first, second]).map(\.id), [CostQueryGroup(key: second.workItemKey, cost: second.cost).id])
        var missingKey = first.key;missingKey["tenant"] = "unassigned"
        let missing = CostQueryGroup(key: missingKey, cost: first.cost, usage: first.usage)
        XCTAssertEqual(missing.tenantText, "租户未知")
        XCTAssertEqual(CostTableSelection().rows([first, second, missing]).count, 3)
        let malformed = try tenantReplay { rows in
            var key = rows[0]["key"] as! [String: String];key.removeValue(forKey: "tenant");rows[0]["key"] = key
        }
        XCTAssertNil(malformed.activityView(period: .today, at: malformed.generatedAt))
    }

    @MainActor
    func testTenantNativeTableShowsBothIdentityColumns() throws {
        let doc = try tenantReplay();let rows = try XCTUnwrap(doc.activityView(period: .today, at: doc.generatedAt)?.groups)
        let host = NSHostingView(rootView: CostActivityTable(rows: rows, scope: "tenant-fixture", preferences: nil))
        host.frame = NSRect(x: 0, y: 0, width: 1100, height: 300);host.layoutSubtreeIfNeeded()
        func table(_ node: NSView) -> NSTableView? {
            if let value = node as? NSTableView { return value }
            return node.subviews.compactMap(table).first
        }
        let grid = try XCTUnwrap(table(host))
        XCTAssertEqual(grid.tableColumns.map { $0.identifier.rawValue }, ["tenant", "agent", "wi", "outcome", "amount", "entrypoint", "node", "runtime", "model"])
        XCTAssertEqual(grid.numberOfRows, CostTableSelection().rows(rows).count)
        if let output = Bundle.main.object(forInfoDictionaryKey: "PulseTestRenderDirectory") as? String,
           let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) {
            host.cacheDisplay(in: host.bounds, to: bitmap)
            try bitmap.representation(using: .png, properties: [:])?.write(to: URL(fileURLWithPath: output).appendingPathComponent("tenant-declared-synthetic-native.png"))
        }
    }
}


extension CostDashboardTests {
    @MainActor
    func testActualPublishedSevenDimensionalPythonSnapshotSurvivesCacheAndNativeTable() throws {
        // Produced by the real Python attach_cost_dashboard from the untouched water-1244 publication.
        let fixture = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("exporter/tests/fixtures/published-tenant-seven-snapshot-v2.json")
        let data = try Data(contentsOf: fixture)
        let snapshot = try SnapshotDecoder().decode(data)
        let doc = try XCTUnwrap(snapshot.costDashboard)
        XCTAssertEqual(doc.sha256, "8ea31f8b6d3641d0cf3d6deafad0c07adedd3c00466da839158963dd43e14a3d")
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: directory) }
        let cacheURL = directory.appendingPathComponent("snapshot.json")
        let cache = FileSnapshotCache(url: cacheURL)
        try cache.save(snapshot, source: data)
        XCTAssertEqual(try Data(contentsOf: cacheURL), data)
        XCTAssertEqual(try cache.load(), snapshot)
        let counts: [CostPeriod: Int] = [.today: 563, .week: 1176, .month: 3918]
        for period in [CostPeriod.today, .week, .month] {
            let view = try XCTUnwrap(doc.activityView(period: period, at: doc.generatedAt))
            XCTAssertEqual(view.watermark, 1244)
            XCTAssertEqual(view.query.groupBy, ["tenant", "agent", "wi", "entrypoint", "node", "runtime", "model"])
            XCTAssertEqual(view.summary.usage.eventCount, counts[period])
            XCTAssertEqual(view.populationScope, "all_registered_tenants")
            XCTAssertTrue(view.groups.filter { $0.key["tenant"] == "owner" }.allSatisfy { $0.tenantText == "owner" })
            XCTAssertTrue(view.groups.filter { $0.key["tenant"] == "unassigned" }.allSatisfy { $0.tenantText == "租户未知" })
            let host = NSHostingView(rootView: CostActivityTable(rows: view.groups, scope: "actual-published-\(period.rawValue)", preferences: nil))
            host.frame = NSRect(x: 0, y: 0, width: 1100, height: 300); host.layoutSubtreeIfNeeded()
            func table(_ node: NSView) -> NSTableView? {
                if let value = node as? NSTableView { return value }
                return node.subviews.compactMap(table).first
            }
            let grid = try XCTUnwrap(table(host))
            XCTAssertEqual(grid.numberOfRows, CostTableSelection().rows(view.groups).count)
            XCTAssertEqual(grid.tableColumns.map { $0.identifier.rawValue }, ["tenant", "agent", "wi", "outcome", "amount", "entrypoint", "node", "runtime", "model"])
        }
    }
}

extension CostDashboardTests {
    private func dashboardView(_ cost: QueryMachineCost, events: Int = 3, groups: [CostQueryGroup] = [],
                               tenant: Bool = false, activeAgents: [String]? = nil) -> CostQueryView {
        let dimensions = (tenant ? ["tenant"] : []) + ["agent", "wi", "entrypoint", "node", "runtime", "model"]
        return CostQueryView(period: "today", dimension: "activity", sourceSchema: "computecost_collaboration_query/v1",
            query: CostQueryScope(fromDate: "2026-10-19", toDate: "2026-10-20", timezone: "Asia/Shanghai",
                                  scope: "activity", groupBy: dimensions, watermark: 1),
            watermark: 1, recordedAt: nil, catalogSha256: nil, catalogObservedAt: nil,
            reportSha256: String(repeating: "a", count: 64),
            summary: CostQuerySummary(cost: cost, usage: CostQueryUsage(knownTotalTokens: nil, eventCount: events,
                sourceCoverage: "unknown", wiInventoryCoverage: "unknown")),
            groups: groups, activeAgents: activeAgents)
    }

    private func cost(full: String? = nil, partial: String? = nil, priced: String?, count: Int?,
                      reasons: [String] = ["attribution_unknown"], unpriced: Int = 0) -> QueryMachineCost {
        let rows = (0..<unpriced).map { CostUnpriced(factRef: "ccf1_\($0)", reason: "missing_or_invalid_price") }
        var value = QueryMachineCost(machineCashUsd: full, partialMachineCashUsd: partial,
            cashBasis: "openrouter_standard_token_cash", reasons: full == nil ? reasons : [], unpriced: rows)
        value.pricedMachineCashUsd = priced; value.pricedEventCount = count
        return value
    }

    /// Closed weeks: a total with adjustments shows the sum and names the entries; old publications are unchanged.
    func testAdjustedTotalShowsSumAndTheAdjustmentNote() throws {
        let plain = dashboardView(cost(full: "5", priced: "5", count: 3))
        XCTAssertEqual(plain.adjustedTotalAmount, Decimal(5))
        XCTAssertNil(plain.adjustmentNote)
        var adjusted = plain
        adjusted.adjustments = CostAdjustments(entryCount: 2, unpricedEntryCount: 0, knownTotalTokens: -4,
                                               pricedMachineCashUsd: "-1.25")
        adjusted.total = CostAdjustedTotal(knownTotalTokens: nil, pricedMachineCashUsd: "3.75")
        XCTAssertEqual(adjusted.adjustedTotalAmount, Decimal(string: "3.75"))
        XCTAssertEqual(adjusted.adjustmentNote, "含调整 −$1.25")
        // The price basis stays on every path; adjustment and retained-data notes are added, never swapped in.
        XCTAssertEqual(CostQueryView.totalCostNote(adjustment: plain.adjustmentNote, retained: nil), "按 API 报价折算")
        XCTAssertEqual(CostQueryView.totalCostNote(adjustment: adjusted.adjustmentNote, retained: nil),
                       "按 API 报价折算 · 含调整 −$1.25")
        XCTAssertEqual(CostQueryView.totalCostNote(adjustment: nil, retained: "截至 10:20"), "按 API 报价折算 · 截至 10:20")
        XCTAssertEqual(CostQueryView.totalCostNote(adjustment: adjusted.adjustmentNote, retained: "截至 10:20"),
                       "按 API 报价折算 · 含调整 −$1.25 · 截至 10:20")
        // F3 (walkthrough 12-03): the full window's total line names the same amount with the tile's word.
        XCTAssertEqual(plain.totalLine(collectionBacklog: nil), "按 API 报价折算 $5.00")
        XCTAssertTrue(plain.totalLine(collectionBacklog: nil).hasPrefix(CostQueryView.priceBasis))
        XCTAssertTrue(CostQueryView.totalCostNote(adjustment: nil, retained: nil).hasPrefix(CostQueryView.priceBasis))
        XCTAssertFalse(plain.totalLine(collectionBacklog: nil).contains("标准成本"))
        XCTAssertEqual(CostText.signedDecimal("-0.5"), Decimal(string: "-0.5"))
        XCTAssertNil(CostText.signedDecimal("--1"))
        let doc = try document { object in
            var views = object["views"] as! [[String: Any]]
            views[0]["adjustments"] = ["entry_count": 1, "unpriced_entry_count": 0, "known_total_tokens": 2,
                                       "priced_machine_cash_usd": "0.3", "tokens": [:], "by_origin": []]
            views[0]["total"] = ["known_total_tokens": NSNull(), "tokens": [:], "priced_machine_cash_usd": "0.3"]
            views[0]["adjustment_only_groups"] = []
            object["views"] = views
        }
        XCTAssertEqual(doc.views[0].adjustments?.entryCount, 1)
        XCTAssertEqual(doc.views[0].total?.pricedMachineCashUsd, "0.3")
        XCTAssertNil(try document().views[0].adjustments, "older publications carry no adjustments")
    }

    /// Unpriced own usage keeps the priced entries; a total that cannot be read keeps the own amount.
    func testAdjustedTotalSurvivesUnpricedOwnUsageAndAnUnreadableTotal() {
        var unpriced = dashboardView(cost(priced: nil, count: 0, unpriced: 3))
        XCTAssertNil(unpriced.totalCostAmount)
        unpriced.adjustments = CostAdjustments(entryCount: 2, unpricedEntryCount: 1, knownTotalTokens: 4,
                                               pricedMachineCashUsd: "0.30")
        unpriced.total = CostAdjustedTotal(knownTotalTokens: nil, pricedMachineCashUsd: "0.30")
        XCTAssertEqual(unpriced.adjustedTotalAmount, Decimal(string: "0.30"))
        XCTAssertEqual(unpriced.adjustmentNote, "含调整 +$0.30（自身用量未计价，1 条调整未计价）")

        var unreadable = dashboardView(cost(full: "5", priced: "5", count: 3))
        unreadable.adjustments = CostAdjustments(entryCount: 1, unpricedEntryCount: 0, knownTotalTokens: 0,
                                                 pricedMachineCashUsd: "1")
        unreadable.total = CostAdjustedTotal(knownTotalTokens: nil, pricedMachineCashUsd: "six")
        XCTAssertEqual(unreadable.adjustedTotalAmount, Decimal(5))
        XCTAssertEqual(unreadable.adjustmentNote, "调整未计入：合计无效")

        // An own cost that contradicts itself still shows no amount at all.
        var incoherent = dashboardView(cost(partial: "4", priced: "3", count: 2, unpriced: 1))
        incoherent.adjustments = unpriced.adjustments
        incoherent.total = unpriced.total
        XCTAssertNil(incoherent.adjustedTotalAmount)
    }

    func testCollectionBacklogMarksTheWholeTableIncomplete() {
        let marker = CollectionBacklog(status: "partial", reason: "observation_backlog",
                                       peers: [.init(id: "ownermac", deferredBundles: 1475)])
        XCTAssertEqual(CollectionBacklog.tableHeadline, "数据未收齐，金额与归属不完整")
        XCTAssertTrue(marker.tableDetail.hasPrefix("ownermac 还有 1475 包观察数据待读。"))
        XCTAssertTrue(marker.tableDetail.contains("不要把这些数字当作完整结果"))
    }

    func testDashboardTotalUsesCompleteAmountThenEveryPricedRow() {
        XCTAssertEqual(dashboardView(cost(full: "5", priced: "5", count: 3)).totalCostAmount, Decimal(5))
        XCTAssertEqual(dashboardView(cost(partial: "4", priced: "4", count: 2, unpriced: 1)).totalCostAmount, Decimal(4))
        // join_conflict withholds the partial amount; the priced rows remain the dashboard total.
        let conflicted = dashboardView(cost(priced: "100.2786", count: 3, reasons: ["join_conflict"]))
        XCTAssertNil(conflicted.summary.cost.amount)
        XCTAssertEqual(conflicted.totalCostAmount, Decimal(string: "100.2786"))
        XCTAssertEqual(conflicted.totalCostExact, "100.2786")
        // Nothing priced: unknown, never zero.
        XCTAssertNil(dashboardView(cost(priced: nil, count: 0, unpriced: 3)).totalCostAmount)
        // Older publications without the priced pair keep the partial amount.
        XCTAssertEqual(dashboardView(cost(partial: "4", priced: nil, count: nil)).totalCostAmount, Decimal(4))
        // A priced total that contradicts the same query is not shown.
        XCTAssertNil(dashboardView(cost(partial: "4", priced: "5", count: 3)).totalCostAmount)
        XCTAssertNil(dashboardView(cost(priced: "1", count: 2, reasons: ["join_conflict"])).totalCostAmount)
        XCTAssertNil(dashboardView(cost(priced: nil, count: 3, reasons: ["join_conflict"])).totalCostAmount)
    }

    func testProofGapsAreNotAnomaliesAndKeepTheAmount() {
        var gapOnly = cost(partial: "2", priced: "2", count: 1, reasons: ["execution_link_unknown", "source_coverage_unknown"])
        gapOnly.anomalies = []; gapOnly.proofGaps = ["execution_link_unknown", "source_coverage_unknown"]
        XCTAssertTrue(gapOnly.isValid)
        XCTAssertFalse(gapOnly.hasAnomaly)
        XCTAssertEqual(gapOnly.note, "")
        XCTAssertEqual(gapOnly.proofGapNote, "部分用量尚未关联执行记录；采集范围尚未完整证明")
        XCTAssertEqual(gapOnly.amount, Decimal(2))
        var mixed = cost(partial: "3", priced: "3", count: 1, reasons: ["attribution_unknown", "source_coverage_unknown"])
        mixed.anomalies = ["attribution_unknown"]; mixed.proofGaps = ["source_coverage_unknown"]
        XCTAssertTrue(mixed.hasAnomaly)
        XCTAssertEqual(mixed.note, "部分用量尚未关联 WI")
        // Older publications without classes keep every reason as an anomaly.
        let legacy = cost(partial: "1", priced: "1", count: 1, reasons: ["source_coverage_unknown"])
        XCTAssertTrue(legacy.hasAnomaly)
        XCTAssertEqual(legacy.proofGapReasons, [])
        // Classes must partition the unchanged reasons.
        var broken = mixed; broken.proofGaps = []
        XCTAssertFalse(broken.isValid)
        var half = mixed; half.proofGaps = nil
        XCTAssertFalse(half.isValid)
        func row(_ wi: String, _ value: QueryMachineCost) -> CostQueryGroup {
            CostQueryGroup(key: ["agent": "pulse", "wi": wi, "entrypoint": "cli", "node": "ownermac", "runtime": "cc", "model": "m"],
                           cost: value, usage: CostGroupUsage(tokens: [:], eventCount: 1, knownTotalTokens: nil))
        }
        // A merged row keeps both classes: the anomaly still reads as one.
        let merged = CostTableSelection().rows([row("wi_a", gapOnly), {
            var other = row("wi_a", mixed); other = CostQueryGroup(key: other.key.merging(["model": "n"]) { $1 },
                                                                   cost: mixed, usage: other.usage); return other }()])
        XCTAssertEqual(merged.count, 1)
        XCTAssertTrue(merged[0].cost.hasAnomaly)
        XCTAssertEqual(merged[0].cost.note, "部分用量尚未关联 WI")
        XCTAssertEqual(merged[0].cost.amount, Decimal(5))
    }

    func testActiveAgentsAcrossTenantsAreCountedOnceAndNamedInDetail() {
        let priced = cost(partial: "1", priced: "1", count: 1)
        func row(_ tenant: String, _ agent: String) -> CostQueryGroup {
            CostQueryGroup(key: ["tenant": tenant, "agent": agent, "wi": "unassigned", "entrypoint": "cli",
                                 "node": "ownermac", "runtime": "cc", "model": "m"], cost: priced,
                           usage: CostGroupUsage(tokens: [:], eventCount: 1, knownTotalTokens: nil))
        }
        let view = dashboardView(priced, events: 3, groups: [row("team-a", "pulse"), row("team-b", "pulse"), row("team-a", "aki")],
                                 tenant: true, activeAgents: ["aki", "pulse"])
        XCTAssertEqual(view.activeAgentCount, 2)
        XCTAssertEqual(view.multiTenantAgents, ["pulse"])
        let inconsistent = dashboardView(priced, groups: [row("team-a", "pulse")], tenant: true, activeAgents: ["aki"])
        XCTAssertNil(inconsistent.activeAgentCount)
    }

    func testCostSourceAttentionExcludesRetiredNodesAndIncludesUnknown() {
        func source(_ label: String, kind: String = "pi", status: String, reason: String? = nil) -> CostSourceDetail {
            CostSourceDetail(label: label, kind: kind, status: status, reason: reason, filesSeen: 0, filesRead: 0,
                filesInvalid: 0, excludedDirectories: 0, latestUsageAt: nil, errors: [:], sourceRef: label)
        }
        let rows = [source("stats-transport-vultr", kind: "receipts", status: "unreachable"),
                    source("vultr.relay_host", kind: "relay_host", status: "partial"),
                    source("vultr.harness_root", kind: "harness_root", status: "unknown"),
                    source("tcloud.harness_root", kind: "harness_root", status: "unknown", reason: "execution_inventory_not_observed"),
                    source("ownermac.codex", kind: "codex", status: "partial", reason: "source_unreadable_or_invalid"),
                    source("native-cc-1", kind: "cc", status: "unknown"),
                    source("ownermac.pi", status: "complete"),
                    source("ownermac.relay_host", kind: "relay_host", status: "partial", reason: "host_usage_pending")]
        // A read native log whose only gap is the unproven execution inventory is a proof gap, not a failure.
        XCTAssertEqual(rows.filter(\.needsAttention).map(\.label), ["ownermac.codex", "native-cc-1"])
        XCTAssertEqual(rows[3].readStatusText, "已读取 · 执行清单未证明完整")
        XCTAssertEqual(rows[0].readStatusText, "节点已退役 · 历史记录保留")
        XCTAssertEqual(rows[0].node, "vultr")
        XCTAssertNil(rows[5].node)
        XCTAssertEqual(CostNode.title("vultr"), "Vultr（已退役）")
        XCTAssertEqual(CostText.reason("execution_evidence_conflict"), "执行记录存在冲突，相关成本待核验")
        XCTAssertEqual(CostText.reason("execution_inventory_not_observed"), "尚未观测到该来源的执行清单")
    }

    @MainActor
    func testWorkItemCellsFollowThePeriodAndRefuseAnotherDay() throws {
        let now = Date(timeIntervalSince1970: 1_792_390_000) // 2026-10-19 13:26 CST, Monday
        func count(_ id: String, _ value: Double) -> Metric {
            Metric(id: id, capabilityID: "s2.ledger_invariants", status: .available, value: .number(value),
                   unit: "count", window: "current", quality: .validated, scope: "test", observedAt: now)
        }
        let metrics = SnapshotMetrics([
            count(MetricID.wiDayCreated, 0), count(MetricID.wiIsoWeekCreated, 0), count(MetricID.wiMonthCreated, 30),
            count(MetricID.wiDayClosed, 1), count(MetricID.wiIsoWeekClosed, 1), count(MetricID.wiMonthClosed, 23)])
        func context(at observed: Date) -> DashboardStatusContext {
            DashboardStatusContext(authority: GlobalAuthorityViewModel(projection: nil),
                relay: RelayViewModel(metrics: metrics, hasSnapshot: true, at: now),
                harness: HarnessViewModel(metrics: metrics, hasSnapshot: true),
                health: .ok, incidents: [], observedAt: observed, runtimeObservations: [observed])
        }
        let current = context(at: now.addingTimeInterval(-60))
        XCTAssertTrue(current.workItemCounts(period: .today, now: now) == (0, 1))
        XCTAssertTrue(current.workItemCounts(period: .week, now: now) == (0, 1))
        XCTAssertTrue(current.workItemCounts(period: .month, now: now) == (30, 23))
        let yesterday = context(at: now.addingTimeInterval(-14 * 3600))
        XCTAssertTrue(yesterday.workItemCounts(period: .month, now: now) == (nil, nil))
        XCTAssertTrue(context(at: now.addingTimeInterval(-2700)).workItemCounts(period: .today, now: now) == (nil, nil))
        XCTAssertEqual(current.currentStatus(now: now, resources: try currentOikosResources(now: now)).note, "14:05 检查")
        // The WI 数 tile: both counts in the value, only the period in the subtitle.
        let month = current.workItemCounts(period: .month, now: now)
        XCTAssertEqual(DashboardStatusContext.workItemCountsValue(month), "30 / 23")
        XCTAssertEqual(DashboardStatusContext.workItemCountsNote(period: .today), "今日新增/关闭")
        XCTAssertEqual(DashboardStatusContext.workItemCountsNote(period: .week), "本周新增/关闭")
        XCTAssertEqual(DashboardStatusContext.workItemCountsNote(period: .month), "本月新增/关闭")
        XCTAssertEqual(DashboardStatusContext.workItemCountsValue((nil, nil)), "— / —")
    }
}


extension CostDashboardTests {
    private func workBoardFixture() -> [Metric] {
        func entry(_ id: String, _ agent: String, kind: String, line: String, status: String, stuck: Bool,
                   mainOnly: Bool = false) -> [String: MetricScalar] {
            ["kind": .string(kind), "id": .string(id), "agent": .string(agent), "line": .string(line),
             "status": .string(status), "stuck": .boolean(stuck), "main_only": .boolean(mainOnly),
             "work_item_id": .string(kind == "wi" ? id : "wi_20261015_422"), "work_item_title": .string("经营 PULSE 平台"),
             "route": .string("Hestia → Pulse"), "purpose": .string(line), "next": .string("Pulse：可接单／拒绝"),
             "timeline": .string("10-21 09:00 发出 · Hestia"), "owner": .string(agent),
             "updated_at": .string("2026-10-25T08:00:00Z"), "created_at": .string("2026-10-15T04:00:00Z")]
        }
        func agent(_ id: String, _ summary: String) -> [String: MetricScalar] {
            ["kind": .string("agent"), "id": .string("agent:" + id), "agent": .string(id),
             "name": .string(id.prefix(1).uppercased() + id.dropFirst()), "summary": .string(summary)]
        }
        let rows: [[String: MetricScalar]] = [
            ["kind": .string("board"), "id": .string("board"), "wi_total": .number(4), "contract_total": .number(2),
             "contracts_available": .boolean(true), "main_total": .number(1)],
            agent("pulse", "待接合同 1（5 天） · 交回待处理 1 · 停滞 WI 1"),
            entry("op_wait", "pulse", kind: "contract", line: "Hestia：GROK 周配额纳入 Stats", status: "待接 5 天", stuck: true, mainOnly: true),
            entry("op_back", "pulse", kind: "contract", line: "Hestia 交回：AGENTS.md 写明声明 WI，并且这一句足够长需要在一行里截断", status: "交回待处理 17 时", stuck: true),
            entry("wi_20261015_938", "pulse", kind: "wi", line: "PULSE 生产态标准 3：存量 WI 清零", status: "10 天没推进", stuck: true),
            entry("wi_20261015_422", "pulse", kind: "wi", line: "经营 PULSE 平台", status: "17 时前", stuck: false, mainOnly: true),
            agent("amanda", "最近 7 时前"), entry("wi_amanda", "amanda", kind: "wi", line: "重建 Agent 工作区", status: "7 时前", stuck: false),
            agent("ken", "最近 8 时前"), entry("wi_ken", "ken", kind: "wi", line: "内容生产 skill 定稿", status: "8 时前", stuck: false),
        ]
        return [Metric(id: MetricID.workBoard, capabilityID: "s2.ledger_invariants", status: .available,
                       value: .rows(rows), unit: "list", window: "current", quality: .validated, scope: "test")]
    }
    func testWorkBoardGroupsByNextMoverAndFiltersMainBodyWorkItemsOnce() {
        let model = WorkBoardViewModel(metrics: SnapshotMetrics(workBoardFixture()))
        XCTAssertEqual(model.countText, "WI 4 · 合同 2")
        XCTAssertEqual(model.groups?.map(\.title), ["Pulse", "Amanda · Ken"])
        XCTAssertEqual(model.stuckCount, 3)
        // 主身筛选只列 WI 自身的主身标签；只投主会话的合同 op_wait 不算。
        XCTAssertEqual(model.mainTotal, 1)
        XCTAssertEqual(model.groups(for: .main)?.flatMap(\.entries).map(\.id), ["wi_20261015_422"])
        XCTAssertEqual(model.groups(for: .main)?.map(\.title), ["Pulse"])
        XCTAssertEqual(model.groups(for: .all)?.flatMap(\.entries).filter { $0.id == "wi_20261015_422" }.count, 1)
    }
    @MainActor
    func testWorkBoardFoldsAgentsLinesAndEvidenceAtPanelWidth() async throws {
        let model = WorkBoardViewModel(metrics: SnapshotMetrics(workBoardFixture()))
        for (groups, entries) in [(Set<String>(), Set<String>()), (Set(["agent:pulse"]), Set<String>()),
                                  (Set(["agent:pulse"]), Set(["op_wait"]))] {
            for dark in [false, true] {
                let host = NSHostingView(rootView: ScrollView {
                    WorkBoardSection(model: model, initiallyExpanded: groups, initiallyExpandedEntries: entries).padding(14)
                }.frame(width: 420, height: 580).background(Color(nsColor: .windowBackgroundColor))
                    .environment(\.colorScheme, dark ? .dark : .light))
                let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 420, height: 580), styleMask: [.titled], backing: .buffered, defer: false)
                window.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
                window.contentView = host; window.orderFront(nil)
                defer { window.orderOut(nil) }
                try await Task.sleep(nanoseconds: 150_000_000); host.layoutSubtreeIfNeeded()
                func find(_ view: NSView, _ id: String) -> NSView? {
                    if view.identifier?.rawValue == id { return view }
                    return view.subviews.compactMap { find($0, id) }.first
                }
                let section = try XCTUnwrap(find(host, "work-board-section"))
                let box = section.convert(section.bounds, to: host)
                XCTAssertEqual(box.minX, 14, accuracy: 1); XCTAssertEqual(box.width, 392, accuracy: 1)
                XCTAssertNotNil(find(host, "work-board-group-agent:pulse"))
                XCTAssertNotNil(find(host, "work-board-group-agents:amanda,ken"))
                XCTAssertEqual(find(host, "work-board-entry-op_wait") != nil, !groups.isEmpty)
                XCTAssertEqual(find(host, "work-board-detail-op_wait") != nil, !entries.isEmpty)
                XCTAssertNil(find(host, "work-board-detail-op_back"))
                XCTAssertEqual(find(host, "work-board-main-wi_20261015_422") != nil, !groups.isEmpty)
                XCTAssertNil(find(host, "work-board-main-wi_20261015_938"))
                XCTAssertNil(find(host, "work-board-main-op_wait"))
                XCTAssertNotNil(find(host, "work-board-filter-all"))
                XCTAssertNotNil(find(host, "work-board-filter-main"))
                if let line = find(host, "work-board-entry-op_back") {
                    let rect = line.convert(line.bounds, to: host)
                    XCTAssertGreaterThanOrEqual(rect.minX, 14); XCTAssertLessThanOrEqual(rect.maxX, 406)
                }
                XCTAssertEqual(host.fittingSize.width, 420, accuracy: 1)
                if let folder = Bundle.main.object(forInfoDictionaryKey: "PulseTestRenderDirectory") as? String,
                   !folder.isEmpty, let rep = host.bitmapImageRepForCachingDisplay(in: host.bounds) {
                    try FileManager.default.createDirectory(atPath: folder, withIntermediateDirectories: true)
                    host.cacheDisplay(in: host.bounds, to: rep)
                    try rep.representation(using: .png, properties: [:])?.write(to: URL(fileURLWithPath: folder)
                        .appendingPathComponent("work-board-420-\(groups.count)-\(entries.count)-\(dark ? "dark" : "light").png"))
                }
            }
        }
    }
    @MainActor
    func testMainBodyFilterListsOnlyLabelledWorkItemsAtPanelWidth() async throws {
        let model = WorkBoardViewModel(metrics: SnapshotMetrics(workBoardFixture()))
        for dark in [false, true] {
            let host = NSHostingView(rootView: ScrollView {
                WorkBoardSection(model: model, filter: .constant(.main)).padding(14)
            }.frame(width: 420, height: 580).background(Color(nsColor: .windowBackgroundColor))
                .environment(\.colorScheme, dark ? .dark : .light))
            let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 420, height: 580), styleMask: [.titled], backing: .buffered, defer: false)
            window.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
            window.contentView = host; window.orderFront(nil)
            defer { window.orderOut(nil) }
            try await Task.sleep(nanoseconds: 150_000_000); host.layoutSubtreeIfNeeded()
            func find(_ view: NSView, _ id: String) -> NSView? {
                if view.identifier?.rawValue == id { return view }
                return view.subviews.compactMap { find($0, id) }.first
            }
            XCTAssertNotNil(find(host, "work-board-entry-wi_20261015_422"))
            XCTAssertNotNil(find(host, "work-board-main-wi_20261015_422"))
            XCTAssertNil(find(host, "work-board-entry-op_wait"))
            XCTAssertNil(find(host, "work-board-entry-wi_20261015_938"))
            XCTAssertNil(find(host, "work-board-entry-wi_amanda"))
            XCTAssertEqual(host.fittingSize.width, 420, accuracy: 1)
        }
    }
    func testMainBodyCountMustMatchLabelledRows() {
        var metrics = workBoardFixture()
        guard case .rows(var rows) = metrics[0].value else { return XCTFail("fixture") }
        rows[0]["main_total"] = .number(2)
        metrics[0] = Metric(id: MetricID.workBoard, capabilityID: "s2.ledger_invariants", status: .available,
                            value: .rows(rows), unit: "list", window: "current", quality: .validated, scope: "test")
        XCTAssertNil(WorkBoardViewModel(metrics: SnapshotMetrics(metrics)).groups)
        rows[0].removeValue(forKey: "main_total")
        metrics[0] = Metric(id: MetricID.workBoard, capabilityID: "s2.ledger_invariants", status: .available,
                            value: .rows(rows), unit: "list", window: "current", quality: .validated, scope: "test")
        let legacy = WorkBoardViewModel(metrics: SnapshotMetrics(metrics))
        XCTAssertNotNil(legacy.groups)
        XCTAssertNil(legacy.mainTotal)
        XCTAssertNil(legacy.groups(for: .main))
    }
    /// 快照里两类 act：主身 WI 自己的请求（关联看板主身行）与挂在非主身 WI 上的
    /// 结构化 owner_decision（无主身行可承接）。形状同 exporter 真实产出，见
    /// test_work_board.test_act_count_splits_into_main_body_rows_and_standalone_requests。
    private func mainBodySnapshot(_ metrics: [Metric]) -> PulseSnapshot {
        let alerts = [
            Alert(eventID: "mainonly-422", projectionStatus: "event_only", severity: .warning,
                  capabilityID: "notify.action_package", title: "经营 PULSE 平台", occurredAt: Date(timeIntervalSince1970: 200),
                  reason: "pulse 名下 · 今天新建 · wi_20261015_422｜pulse 名下,尚未发出 handoff；要动手去开这张 wi",
                  tier: .act, workItemID: "wi_20261015_422"),
            // 导出形状：标题是通用模板，首行在 reason，多行原文在 detail，WI 来自 ref_ids。
            Alert(eventID: "alert-decision", projectionStatus: "event_only", severity: .critical,
                  capabilityID: "notify.action_package", title: "Monitoring red line was raised",
                  occurredAt: Date(timeIntervalSince1970: 100),
                  reason: "07-22 15:00(UTC+8) 起 · wi_20261015_938｜wi_20261015_938 的发布方式需要大鸟拍板", tier: .act,
                  workItemID: "wi_20261015_938", detail: "wi_20261015_938 的发布方式需要大鸟拍板\nA：今晚原生部署；B：等周末整批部署"),
            Alert(eventID: "alert-watch", projectionStatus: "event_only", severity: .warning,
                  capabilityID: "notify.action_package", title: "我在盯", occurredAt: Date(timeIntervalSince1970: 50),
                  reason: "pulse｜不计入", tier: .watch),
        ]
        return PulseSnapshot(schemaVersion: PulseSnapshot.supportedSchemaVersion,
            generatedAt: Date(timeIntervalSince1970: 1_784_000_000), expiresAt: Date(timeIntervalSince1970: 1_784_000_180),
            baselineVersion: "test", overall: OverallStatus(runtimeHealth: .ok, coverage: .full, openIncidentCount: 0, headline: "test"),
            capabilities: [], incidents: [], metrics: metrics, alerts: alerts, alertTiers: AlertTiers(act: 2, watch: 1, done: 0),
            provenance: Provenance(producer: Producer(name: "pulse-stats-snapshot", version: "0.1.0"), sourceRevisions: [:], sources: []))
    }
    private func boardMetrics(mainTotal: Int?, labelled: Bool = true) -> [Metric] {
        var metrics = workBoardFixture()
        guard case .rows(var rows) = metrics[0].value else { XCTFail("fixture"); return metrics }
        if let mainTotal { rows[0]["main_total"] = .number(Double(mainTotal)) } else { rows[0].removeValue(forKey: "main_total") }
        if !labelled, let index = rows.firstIndex(where: { $0["id"]?.string == "wi_20261015_422" }) {
            rows[index]["main_only"] = .boolean(false)
        }
        metrics[0] = Metric(id: MetricID.workBoard, capabilityID: "s2.ledger_invariants", status: .available,
                            value: .rows(rows), unit: "list", window: "current", quality: .validated, scope: "test")
        return metrics
    }
    /// 标题入口的主身数只数点进去看得到的主身行；其余 act 作为独立请求逐条列出，
    /// 主身 + 请求 = 菜单 WI 数，计入的每件都有详情入口。
    func testHeaderMainBodyCountMatchesRowsAndStandaloneRequestsCoverTheRestOfAct() throws {
        func board(_ metrics: [Metric]) -> (TriageViewModel, WorkBoardViewModel) {
            let triage = TriageViewModel(snapshot: mainBodySnapshot(metrics))
            return (triage, WorkBoardViewModel(metrics: SnapshotMetrics(metrics), actAlerts: triage.act))
        }
        let (triage, model) = board(boardMetrics(mainTotal: 1))
        XCTAssertEqual(triage.actCount, 2)
        XCTAssertEqual(model.verifiedMainTotal, 1)
        XCTAssertEqual(model.groups(for: .main)?.flatMap(\.entries).map(\.id), ["wi_20261015_422"])
        XCTAssertEqual(model.requests.map(\.id), ["alert-decision"])
        XCTAssertEqual((model.verifiedMainTotal ?? 0) + model.requests.count, triage.actCount)
        XCTAssertEqual(model.mainEntryText, "在办 · 主身 1 · 请求 1")

        // 审核复现的形状：在办 WI 都不带主身标签，只有一条 owner_decision；主身数不能借 act 说成 1。
        let (plainTriage, plain) = board(boardMetrics(mainTotal: 0, labelled: false))
        XCTAssertEqual(plain.verifiedMainTotal, 0)
        XCTAssertEqual(plain.groups(for: .main)?.isEmpty, true)
        XCTAssertEqual(plain.requests.map(\.id), ["mainonly-422", "alert-decision"])
        XCTAssertEqual(plain.requests.count, plainTriage.actCount)
        XCTAssertEqual(plain.mainEntryText, "在办 · 主身 0 · 请求 2")

        // 看板计数不守恒或旧 exporter：主身数待核验，act 全部作为请求可见。
        for metrics in [boardMetrics(mainTotal: 2), boardMetrics(mainTotal: nil)] {
            let (_, unverified) = board(metrics)
            XCTAssertNil(unverified.verifiedMainTotal)
            XCTAssertEqual(unverified.requests.count, 2)
            XCTAssertEqual(unverified.mainEntryText, "在办 · 主身 待核验 · 请求 2")
        }
        let quiet = WorkBoardViewModel(metrics: SnapshotMetrics(boardMetrics(mainTotal: 1)), actAlerts: [])
        XCTAssertEqual(quiet.mainEntryText, "在办 · 主身 1")
    }
    @MainActor
    func testMainBodyFilterShowsStandaloneRequestsWithDetailsAtPanelWidth() async throws {
        let triage = TriageViewModel(snapshot: mainBodySnapshot(boardMetrics(mainTotal: 1)))
        let verified = WorkBoardViewModel(metrics: SnapshotMetrics(boardMetrics(mainTotal: 1)), actAlerts: triage.act)
        let unreadable = WorkBoardViewModel(metrics: SnapshotMetrics([]), actAlerts: triage.act)
        for (model, expanded) in [(verified, false), (verified, true), (unreadable, false)] {
            let host = NSHostingView(rootView: ScrollView {
                WorkBoardSection(model: model, filter: .constant(.main),
                                 initiallyExpandedEntries: expanded ? ["request:alert-decision"] : []).padding(14)
            }.frame(width: 420, height: 580).background(Color(nsColor: .windowBackgroundColor)))
            let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 420, height: 580), styleMask: [.titled], backing: .buffered, defer: false)
            window.appearance = NSAppearance(named: .aqua)
            window.contentView = host; window.orderFront(nil)
            defer { window.orderOut(nil) }
            try await Task.sleep(nanoseconds: 150_000_000); host.layoutSubtreeIfNeeded()
            func find(_ view: NSView, _ id: String) -> NSView? {
                if view.identifier?.rawValue == id { return view }
                return view.subviews.compactMap { find($0, id) }.first
            }
            XCTAssertNotNil(find(host, "work-board-requests"))
            let row = try XCTUnwrap(find(host, "work-board-request-alert-decision"))
            let rect = row.convert(row.bounds, to: host)
            XCTAssertGreaterThanOrEqual(rect.minX, 14); XCTAssertLessThanOrEqual(rect.maxX, 406)
            XCTAssertEqual(find(host, "work-board-request-detail-alert-decision") != nil, expanded)
            XCTAssertNil(find(host, "work-board-request-alert-watch"))
            if model.groups != nil {
                // 主身 WI 由看板行承接，不再作为请求重复。
                XCTAssertNotNil(find(host, "work-board-entry-wi_20261015_422"))
                XCTAssertNil(find(host, "work-board-request-mainonly-422"))
            } else {
                XCTAssertNotNil(find(host, "work-board-request-mainonly-422"))
            }
            XCTAssertEqual(host.fittingSize.width, 420, accuracy: 1)
        }
    }
    /// 请求来源（notify.action_package）未读全时，主身 0、请求 0 不能读成“确定没有”；已读项照列。
    func testUnreadRequestSourceIsMarkedInsteadOfShowingACertainZero() {
        let empty = WorkBoardViewModel(metrics: SnapshotMetrics(boardMetrics(mainTotal: 0, labelled: false)),
                                       actAlerts: [], actTotal: 0, requestSourceCurrent: false)
        XCTAssertEqual(empty.verifiedMainTotal, 0)
        XCTAssertEqual(empty.mainEntryText, "在办 · 主身 0 · 请求未读全")
        XCTAssertTrue(empty.mainEntryNeedsAttention)
        XCTAssertNotNil(empty.unreadNotice)
        XCTAssertNil(empty.mismatchNotice)

        let triage = TriageViewModel(snapshot: mainBodySnapshot(boardMetrics(mainTotal: 1)))
        let partial = WorkBoardViewModel(metrics: SnapshotMetrics(boardMetrics(mainTotal: 1)), actAlerts: triage.act,
                                         actTotal: triage.actCount, requestSourceCurrent: false)
        XCTAssertEqual(partial.requests.map(\.id), ["alert-decision"])
        XCTAssertEqual(partial.mainEntryText, "在办 · 主身 1 · 请求 1 未读全")
        XCTAssertNotNil(partial.unreadNotice)

        let current = WorkBoardViewModel(metrics: SnapshotMetrics(boardMetrics(mainTotal: 0, labelled: false)),
                                         actAlerts: [], actTotal: 0, requestSourceCurrent: true)
        XCTAssertEqual(current.mainEntryText, "在办 · 主身 0")
        XCTAssertFalse(current.mainEntryNeedsAttention)
        XCTAssertNil(current.unreadNotice)
    }
    /// 汇总 alert_tiers.act 与明细分开解码；拆出的 主身 + 请求 与菜单数不符时就地标注。
    func testDecompositionThatDisagreesWithTheMenuActTotalIsMarked() {
        let triage = TriageViewModel(snapshot: mainBodySnapshot(boardMetrics(mainTotal: 1)))
        let short = WorkBoardViewModel(metrics: SnapshotMetrics(boardMetrics(mainTotal: 1)), actAlerts: triage.act,
                                       actTotal: 3, requestSourceCurrent: true)
        XCTAssertEqual(short.decomposedTotal, 2)
        XCTAssertFalse(short.matchesActTotal)
        XCTAssertEqual(short.mainEntryText, "在办 · 主身 1 · 请求 1 · 菜单计 3")
        XCTAssertEqual(short.mismatchNotice, "菜单 WI 数为 3，此处 主身 1 + 请求 1 = 2，明细待更新")
        // 汇总有数、明细一条没到（旧面板的「明细待更新」情形）。
        let missing = WorkBoardViewModel(metrics: SnapshotMetrics(boardMetrics(mainTotal: 0, labelled: false)),
                                         actAlerts: [], actTotal: 2, requestSourceCurrent: true)
        XCTAssertEqual(missing.mainEntryText, "在办 · 主身 0 · 菜单计 2")
        XCTAssertTrue(missing.mainEntryNeedsAttention)
        // 看板未验证：act 全在请求里，只与请求数比。
        let unverified = WorkBoardViewModel(metrics: SnapshotMetrics(boardMetrics(mainTotal: 2)), actAlerts: triage.act,
                                            actTotal: 2, requestSourceCurrent: true)
        XCTAssertTrue(unverified.matchesActTotal)
        XCTAssertNil(unverified.mismatchNotice)
        let matching = WorkBoardViewModel(metrics: SnapshotMetrics(boardMetrics(mainTotal: 1)), actAlerts: triage.act,
                                          actTotal: triage.actCount, requestSourceCurrent: true)
        XCTAssertTrue(matching.matchesActTotal)
        XCTAssertNil(matching.mismatchNotice)
        XCTAssertEqual(matching.mainEntryText, "在办 · 主身 1 · 请求 1")
    }
    @MainActor
    func testMainBodyFilterShowsUnreadAndMismatchNoticesInPlace() async throws {
        let triage = TriageViewModel(snapshot: mainBodySnapshot(boardMetrics(mainTotal: 1)))
        let metrics = SnapshotMetrics(boardMetrics(mainTotal: 1))
        let cases: [(WorkBoardViewModel, unread: Bool, mismatch: Bool)] = [
            (WorkBoardViewModel(metrics: metrics, actAlerts: triage.act, actTotal: 2, requestSourceCurrent: true), false, false),
            (WorkBoardViewModel(metrics: metrics, actAlerts: triage.act, actTotal: 2, requestSourceCurrent: false), true, false),
            (WorkBoardViewModel(metrics: metrics, actAlerts: triage.act, actTotal: 3, requestSourceCurrent: true), false, true),
            (WorkBoardViewModel(metrics: SnapshotMetrics([]), actAlerts: [], actTotal: 0, requestSourceCurrent: false), true, false),
        ]
        for (model, unread, mismatch) in cases {
            let host = NSHostingView(rootView: ScrollView {
                WorkBoardSection(model: model, filter: .constant(.main)).padding(14)
            }.frame(width: 420, height: 580).background(Color(nsColor: .windowBackgroundColor)))
            let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 420, height: 580), styleMask: [.titled], backing: .buffered, defer: false)
            window.appearance = NSAppearance(named: .aqua)
            window.contentView = host; window.orderFront(nil)
            defer { window.orderOut(nil) }
            try await Task.sleep(nanoseconds: 150_000_000); host.layoutSubtreeIfNeeded()
            func find(_ view: NSView, _ id: String) -> NSView? {
                if view.identifier?.rawValue == id { return view }
                return view.subviews.compactMap { find($0, id) }.first
            }
            XCTAssertEqual(find(host, "work-board-request-unread") != nil, unread)
            XCTAssertEqual(find(host, "work-board-request-mismatch") != nil, mismatch)
            // 已读请求照列，降级只加说明、不藏明细。
            XCTAssertEqual(find(host, "work-board-request-alert-decision") != nil, !model.requests.isEmpty)
            for id in ["work-board-request-unread", "work-board-request-mismatch"] {
                if let notice = find(host, id) {
                    let rect = notice.convert(notice.bounds, to: host)
                    XCTAssertGreaterThanOrEqual(rect.minX, 14); XCTAssertLessThanOrEqual(rect.maxX, 406)
                }
            }
            XCTAssertEqual(host.fittingSize.width, 420, accuracy: 1)
        }
    }
    /// 由 Python 真实导出链路生成的快照（test_work_board 绑定同一文件，导出一变即红）。
    private func ownerDecisionExport() throws -> PulseSnapshot {
        let url = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("exporter/tests/fixtures/owner-decision-request-snapshot.json")
        return try SnapshotDecoder().decode(Data(contentsOf: url))
    }
    private func exportedBoard(_ snapshot: PulseSnapshot) -> (TriageViewModel, WorkBoardViewModel) {
        let triage = TriageViewModel(snapshot: snapshot)
        return (triage, WorkBoardViewModel(metrics: SnapshotMetrics(snapshot), actAlerts: triage.act,
            actTotal: triage.actCount,
            requestSourceCurrent: snapshot.capabilities.first(where: { $0.id == "notify.action_package" })?.freshness.state == .fresh))
    }
    func testExportedOwnerDecisionKeepsItsDecisionLineAndNamedWorkItem() throws {
        let (triage, board) = exportedBoard(try ownerDecisionExport())
        XCTAssertEqual(triage.actCount, 2)
        XCTAssertEqual(board.verifiedMainTotal, 1)
        XCTAssertTrue(board.matchesActTotal)
        XCTAssertEqual(board.mainEntryText, "在办 · 主身 1 · 请求 1")
        let request = try XCTUnwrap(board.requests.first)
        XCTAssertEqual(board.requests.count, 1)
        // 决策在原文第二行；标题只是模板，一行摘要也没有它。
        XCTAssertTrue(request.originalText.components(separatedBy: "\n").contains("A：今晚原生部署；B：等周末整批部署"))
        XCTAssertFalse(request.title.contains("A："))
        XCTAssertFalse(request.body.contains("A："))
        XCTAssertEqual(request.relatedWorkItemText, "wi_20260720_001")
    }
    func testOldExportWithoutDetailOrWorkItemSaysUnknown() {
        let old = TriagedAlert(Alert(eventID: "old", projectionStatus: "event_only", severity: .critical,
            capabilityID: "notify.action_package", title: "Monitoring red line was raised", occurredAt: Date(timeIntervalSince1970: 0),
            reason: "1 次｜只有首行", tier: .act))
        XCTAssertEqual(old.originalText, "只有首行")
        XCTAssertEqual(old.relatedWorkItemText, "未知")
    }
    /// 主身 WI 上另有一条结构化决策：主身行只承接 WI 自身那条，决策仍作为请求可见，计数对得上菜单。
    func testStructuredDecisionOnAMainBodyWorkItemStaysAVisibleRequest() {
        let own = Alert(eventID: "mainonly-422", projectionStatus: "event_only", severity: .warning,
            capabilityID: "notify.action_package", title: "经营 PULSE 平台", occurredAt: Date(timeIntervalSince1970: 100),
            reason: "pulse 名下｜/wi wi_20261015_422", tier: .act, workItemID: "wi_20261015_422")
        let decision = Alert(eventID: "alert-422", projectionStatus: "event_only", severity: .critical,
            capabilityID: "notify.action_package", title: "Monitoring red line was raised", occurredAt: Date(timeIntervalSince1970: 200),
            reason: "起｜要拍板", tier: .act, workItemID: "wi_20261015_422", detail: "要拍板\nA 或 B")
        let board = WorkBoardViewModel(metrics: SnapshotMetrics(boardMetrics(mainTotal: 1)),
            actAlerts: [TriagedAlert(decision), TriagedAlert(own)], actTotal: 2, requestSourceCurrent: true)
        XCTAssertEqual(board.requests.map(\.id), ["alert-422"])
        XCTAssertTrue(board.matchesActTotal)
        XCTAssertEqual(board.mainEntryText, "在办 · 主身 1 · 请求 1")
    }
    @MainActor
    func testExportedOwnerDecisionShowsDecisionLineAndWorkItemWhenExpanded() async throws {
        let (_, board) = exportedBoard(try ownerDecisionExport())
        let id = try XCTUnwrap(board.requests.first?.id)
        for expanded in [false, true] {
            let host = NSHostingView(rootView: ScrollView {
                WorkBoardSection(model: board, filter: .constant(.main),
                                 initiallyExpandedEntries: expanded ? ["request:" + id] : []).padding(14)
            }.frame(width: 420, height: 580).background(Color(nsColor: .windowBackgroundColor)))
            let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 420, height: 580), styleMask: [.titled], backing: .buffered, defer: false)
            window.appearance = NSAppearance(named: .aqua)
            window.contentView = host; window.orderFront(nil)
            defer { window.orderOut(nil) }
            try await Task.sleep(nanoseconds: 150_000_000); host.layoutSubtreeIfNeeded()
            func find(_ view: NSView, _ anchor: String) -> NSView? {
                if view.identifier?.rawValue == anchor { return view }
                return view.subviews.compactMap { find($0, anchor) }.first
            }
            XCTAssertNotNil(find(host, "work-board-request-" + id))
            XCTAssertNotNil(find(host, "work-board-entry-wi_20260720_002"))
            XCTAssertEqual(find(host, "work-board-request-original-" + id) != nil, expanded)
            XCTAssertEqual(find(host, "work-board-request-wi-" + id) != nil, expanded)
            if expanded {
                // 原文块高度至少容纳两行：第二行（A/B 决策）没被截成一行。
                let original = try XCTUnwrap(find(host, "work-board-request-original-" + id))
                XCTAssertGreaterThan(original.bounds.height, NSFont.systemFont(ofSize: NSFont.smallSystemFontSize).boundingRectForFont.height * 1.5)
                let rect = original.convert(original.bounds, to: host)
                XCTAssertGreaterThanOrEqual(rect.minX, 14); XCTAssertLessThanOrEqual(rect.maxX, 406)
            }
            XCTAssertEqual(host.fittingSize.width, 420, accuracy: 1)
        }
    }
    func testWorkBoardSaysUnknownInsteadOfEmptyWhenUnreadable() {
        let model = WorkBoardViewModel(metrics: SnapshotMetrics([]))
        XCTAssertNil(model.groups)
        XCTAssertNil(model.countText)
    }
}


extension CostDashboardTests {
    /// The GROK row expands to reset and read time; without a reading it states the reason.
    @MainActor func testGrokQuotaPanelShowsResetReadTimeOrReason() async throws {
        let now = Date(timeIntervalSince1970: 1_792_569_600)
        let scope = "Grok account weekly pool; not per-bot cost"
        func metric(_ id: String, _ value: MetricValue, _ unit: String, available: Bool = true,
                    observed: Date? = nil, reason: String? = nil) -> Metric {
            Metric(id: id, capabilityID: "s1.request_trace_capture", status: available ? .available : .unknown,
                   value: value, unit: unit, window: "provider_week", quality: available ? .validated : .insufficient,
                   scope: scope, observedAt: observed ?? now.addingTimeInterval(-600), reason: reason)
        }
        let reading = SnapshotMetrics([
            metric(MetricID.grokUsedPercent, .number(87.38812), "percent"),
            metric(MetricID.grokResetsAt, .number(now.addingTimeInterval(6 * 86400).timeIntervalSince1970), "unix_seconds"),
            metric(MetricID.grokPeriodStart, .number(now.addingTimeInterval(-86400).timeIntervalSince1970), "unix_seconds"),
            metric(MetricID.grokPlanLabel, .text("Grok Bot Plan"), "text"),
        ])
        let login = SnapshotMetrics([metric(MetricID.grokUsedPercent, .null, "percent", available: false,
                                            reason: "grok_login_invalid")])
        for (name, metrics, unavailable) in [("available", reading, false), ("login-invalid", login, true)] {
            let relay = RelayViewModel(metrics: metrics, hasSnapshot: true, at: now)
            let context = DashboardStatusContext(authority: GlobalAuthorityViewModel(projection: nil), relay: relay,
                harness: HarnessViewModel(metrics: SnapshotMetrics([]), hasSnapshot: true), health: .ok, incidents: [],
                observedAt: now, runtimeObservations: [now])
            let view = CostDashboardView(document: nil, now: now, initialGrokQuotaExpanded: true,
                                         tablePreferences: nil, statusContext: context)
            let host = NSHostingView(rootView: ScrollView { view.padding(14) }.frame(width: 420, height: 700))
            let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 420, height: 700), styleMask: [.titled],
                                  backing: .buffered, defer: false)
            window.contentView = host; window.orderFront(nil)
            defer { window.orderOut(nil) }
            try await Task.sleep(nanoseconds: 150_000_000); host.layoutSubtreeIfNeeded()
            func ids(_ v: NSView) -> [String] { [v.identifier?.rawValue].compactMap { $0 } + v.subviews.flatMap(ids) }
            let found = Set(ids(host))
            XCTAssertTrue(found.contains("dashboard-grok-quota"), name)
            XCTAssertTrue(found.contains("grok-quota-reset-detail"), name)
            XCTAssertTrue(found.contains("grok-quota-observed-detail"), name)
            XCTAssertEqual(found.contains("grok-quota-unavailable"), unavailable, name)
            if let folder = Bundle.main.object(forInfoDictionaryKey: "PulseTestRenderDirectory") as? String,
               !folder.isEmpty, let image = host.bitmapImageRepForCachingDisplay(in: host.bounds) {
                host.cacheDisplay(in: host.bounds, to: image)
                try image.representation(using: .png, properties: [:])?.write(to: URL(fileURLWithPath: folder)
                    .appendingPathComponent("grok-quota-\(name)-420.png"))
            }
        }
    }
}


extension CostDashboardTests {
    private func pullRequest(_ number: Int, _ at: String, score: Int? = 92) -> WIPullRequest {
        WIPullRequest(repository: "bigbird-online/PULSE", number: number, mergeCommit: String(repeating: "f", count: 40),
                      mergedAt: SnapshotDecoder.parseISO8601(at), score: score, reviewedRounds: 1,
                      decision: score == nil ? "human" : "review")
    }

    private func outputs(_ items: [WIPullRequestWorkItem], status: String = "complete",
                         unreadable: [String] = []) -> WIPullRequestOutputs {
        let known = Set(items.flatMap { $0.pullRequests.map(\.id) }).count
        return WIPullRequestOutputs(status: status, reason: nil, metricScope: "wi_kernel_merged_pull_requests_in_period",
            count: status == "complete" ? known : nil, knownCount: known, workItems: items,
            unreadableWorkItems: unreadable, timeUnknownCount: 0)
    }

    private func activityRow(_ wi: String, agent: String = "pulse", events: Int = 1) -> CostQueryGroup {
        let key = ["agent": agent, "wi": wi, "entrypoint": "feishu", "node": "tcloud", "runtime": "cc", "model": "m"]
        return CostQueryGroup(key: key, cost: cost(partial: events > 0 ? "3" : nil, priced: nil, count: nil),
                              usage: CostGroupUsage(tokens: [:], eventCount: events, knownTotalTokens: nil))
    }

    func testOutputColumnShowsKernelMergedPullRequestsAndUnknownIsNotZero() {
        let merged = WIPullRequestWorkItem(wi: "wi_20261019_001", count: 2, costUsd: "3", costComplete: false,
            costPerPullRequestUsd: "1.500000",
            pullRequests: [pullRequest(1417, "2026-10-19T02:00:00Z"), pullRequest(1421, "2026-10-19T03:00:00Z", score: nil)])
        let only = WIPullRequestWorkItem(wi: "wi_20261019_003", count: 1, costUsd: nil, costComplete: false,
            costPerPullRequestUsd: nil, pullRequests: [pullRequest(9, "2026-10-19T04:00:00Z")])
        var view = dashboardView(cost(partial: "6", priced: "6", count: 2), events: 2,
            groups: [activityRow("wi_20261019_001"), activityRow("wi_20261019_002"), activityRow("cron")])
        view.pullRequestOutputs = outputs([merged, only])
        view.pullRequestOnlyGroups = [activityRow("wi_20261019_003", agent: "aki", events: 0)]
        let rows = view.naming([]).presentationRows
        XCTAssertEqual(rows.map(\.outputText), ["2 个 PR · 成果未提供", "0 个 PR · 成果未提供", "—", "1 个 PR · 成果未提供"])
        XCTAssertEqual(rows.first?.pullRequests?.item?.costText, "WI 本期 $3.00 · 每 PR $1.50（已计价部分，完整成本未知）")
        XCTAssertEqual(rows.first?.pullRequests?.item?.pullRequests.map(\.reviewText),
                       ["审核 92 分 · 1 轮", "无审核分 · 1 轮 · 人类确认合并"])
        XCTAssertEqual(rows.last?.pullRequests?.item?.costText, "本期无用量记录，成本未提供")
        XCTAssertNil(rows.first?.outcomeCount, "Accepted Outcomes stay a separate measure")
        // Unreadable WI records and an unavailable source are unknown, never zero.
        view.pullRequestOutputs = outputs([merged], status: "partial", unreadable: ["wi_20261019_002"])
        XCTAssertEqual(view.naming([]).presentationRows.map(\.outputText), ["2 个 PR · 成果未提供", "未提供", "—"])
        view.pullRequestOutputs = outputs([], status: "unavailable")
        XCTAssertEqual(view.naming([]).presentationRows.map(\.outputText), ["未提供", "未提供", "—"])
        // A PR outside the period or a count that does not conserve is not used.
        view.pullRequestOutputs = outputs([WIPullRequestWorkItem(wi: "wi_20261019_001", count: 1, costUsd: nil,
            costComplete: false, costPerPullRequestUsd: nil, pullRequests: [pullRequest(1, "2026-10-20T02:00:00Z")])])
        XCTAssertNil(view.validPullRequests)
        XCTAssertEqual(view.naming([]).presentationRows.map(\.outputText), ["未提供", "未提供", "—"])
        view.pullRequestOutputs = WIPullRequestOutputs(status: "complete", reason: nil,
            metricScope: "wi_kernel_merged_pull_requests_in_period", count: 5, knownCount: 5, workItems: [merged],
            unreadableWorkItems: [], timeUnknownCount: 0)
        XCTAssertNil(view.validPullRequests)
    }

    func testChildRowsNameTheirParentAndTheParentRowCarriesTheFamilyTotal() throws {
        let parent = "wi_20261019_001", child = "wi_20261019_004"
        var view = dashboardView(cost(partial: "6", priced: "6", count: 2), events: 2,
            groups: [activityRow(parent), activityRow(child)])
        view.workItemFamilies = [CostWorkItemFamily(wi: parent, children: [child], costUsd: "6",
                                                    costComplete: false, pullRequestCount: 3)]
        let items = [CostWorkItem(id: parent, title: "父事项", summary: nil, status: "active"),
                     CostWorkItem(id: child, title: "子事项", summary: nil, status: "completed", parent: parent)]
        let rows = view.naming(items).presentationRows
        XCTAssertEqual(rows.map { CostTableColumn.wi.text($0) }, [parent, "↳ " + child])
        XCTAssertEqual(rows.last?.parentWorkItem?.title, "父事项")
        // The expanded detail marks the child too: headline, ID line and its own outcomes.
        XCTAssertEqual(rows.map(\.detailHeadline), ["父事项", "↳ 子事项"])
        XCTAssertEqual(rows.map(\.detailWorkItemLine), [parent + " · 进行中", "↳ " + child + " · 已完成"])
        XCTAssertEqual(rows.last?.outcomeWorkItemText(child), "↳ " + child)
        XCTAssertEqual(rows.last?.outcomeWorkItemText(parent), parent)
        XCTAssertEqual(rows.first?.outcomeWorkItemText(parent), parent)
        XCTAssertNil(activityRow(child).detailWorkItemLine)
        XCTAssertEqual(activityRow(child).detailHeadline, child)
        XCTAssertNil(rows.last?.family)
        XCTAssertEqual(rows.first?.family?.text, "含子 WI 合计（本 WI 与 1 个子 WI）：$6.00（已计价部分） · 3 个 PR")
        // Filtering by the child's identity still finds its row.
        var selection = CostTableSelection(); selection.filters[.wi] = child
        XCTAssertEqual(selection.rows(rows).map { $0.key["wi"] }, [child])
        // An unknown PR count stays unknown; an invalid family is not shown.
        view.workItemFamilies = [CostWorkItemFamily(wi: parent, children: [child], costUsd: nil,
                                                    costComplete: false, pullRequestCount: nil)]
        XCTAssertEqual(view.naming(items).presentationRows.first?.family?.text, "含子 WI 合计（本 WI 与 1 个子 WI）：金额未提供 · PR 未提供")
        view.workItemFamilies = [CostWorkItemFamily(wi: parent, children: [], costUsd: "1",
                                                    costComplete: true, pullRequestCount: 0)]
        XCTAssertNil(view.naming(items).presentationRows.first?.family)
    }

    func testAgentReviewedChildOutcomeIsNotShownAsHumanAcceptance() throws {
        let json = #"{"outcome_ref":"o","fact_ref":"f","wi":"wi_20261019_004","responsible":"pulse","status":"accepted","counted":true,"occurred_at":"2026-10-19T02:00:00Z","candidate_ref":"c","artifact_ref":"a","acceptance_ref":"r","review_decisions":[],"review_refs":[],"evidence_refs":[],"title":null,"summary":null,"verification_level":"self_with_controls"}"#
        let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
        decoder.dateDecodingStrategy = .iso8601
        let item = try decoder.decode(WIOutcomeItem.self, from: Data(json.utf8))
        XCTAssertEqual(item.statusText, "主会话审核通过（非人类验收）")
        let older = try decoder.decode(WIOutcomeItem.self, from: Data(json.replacingOccurrences(
            of: #","verification_level":"self_with_controls""#, with: "").utf8))
        XCTAssertNil(older.verificationLevel)
        XCTAssertEqual(older.statusText, "已接受")
    }

    func testPullRequestAnomaliesNeverBecomeZeroWhenUnverified() throws {
        let merge: [String: Any] = ["repository": "bigbird-online/Oikos", "number": 12,
            "merged_at": "2026-09-12T01:00:00Z", "merge_commit": String(repeating: "e", count: 40), "title": "Fix"]
        let verified: [String: Any] = [
            "status": "verified", "reason": NSNull(), "observed_at": "2026-09-13T01:00:00Z",
            "since": "2026-09-06T01:00:00Z", "window_days": 7, "enforced_since": "2026-09-10", "repositories": [],
            "unrecorded_merges": ["count": 1, "items": [merge]],
            "unenforced_merges": ["count": 0, "items": []],
            "direct_commits": ["count": 0, "items": []]]
        let doc = try document { $0["pull_request_anomalies"] = verified }
        let anomalies = try XCTUnwrap(doc.pullRequestAnomalies)
        XCTAssertEqual(anomalies.headline, "近 7 天 未经内核合并 1 个 · 直接提交 main 0 个")
        XCTAssertTrue(anomalies.needsAttention)
        XCTAssertEqual(anomalies.unrecordedMerges?.items.first?.id, "bigbird-online/Oikos#12")
        // Without an enforcement date GitHub merges are not an anomaly and are not shown.
        var unset = verified
        unset["enforced_since"] = NSNull()
        unset["unrecorded_merges"] = ["count": 0, "items": []]
        unset["unenforced_merges"] = ["count": 1, "items": [merge]]
        let reference = try XCTUnwrap(try document { $0["pull_request_anomalies"] = unset }.pullRequestAnomalies)
        XCTAssertEqual(reference.headline, "近 7 天 直接提交 main 0 个")
        XCTAssertFalse(reference.needsAttention)
        unset["direct_commits"] = ["count": 1, "items": [["repository": "bigbird-online/PULSE",
            "sha": String(repeating: "c", count: 40), "committed_at": "2026-09-12T01:00:00Z", "title": "push", "author": "x"]]]
        XCTAssertTrue(try XCTUnwrap(try document { $0["pull_request_anomalies"] = unset }.pullRequestAnomalies).needsAttention)
        var unverified = verified
        unverified["status"] = "unverified"; unverified["reason"] = "audit_stale"
        let stale = try XCTUnwrap(try document { $0["pull_request_anomalies"] = unverified }.pullRequestAnomalies)
        XCTAssertNil(stale.mergeCount)
        XCTAssertEqual(stale.headline, "PR 产出异常未核验：GitHub 读取已过期")
        // A malformed carrier neither erases the cost document nor reads as zero.
        let broken = try document { $0["pull_request_anomalies"] = "malformed" }
        XCTAssertFalse(broken.views.isEmpty)
        XCTAssertEqual(broken.pullRequestAnomalies?.status, "unverified")
        XCTAssertFalse(broken.pullRequestAnomalies?.needsAttention ?? true)
    }

    func testUnregisteredPullRequestsAreHintsBesideThePeriodCount() throws {
        let item: [String: Any] = ["repository": "bigbird-online/Oikos", "number": 189, "merged_at": "2026-11-04T06:43:15Z",
            "title": "Publish", "head_ref": "hestia/kr1-publish", "agent_hint": "hestia"]
        let week: [String: Any] = ["from_date": "2026-11-02", "to_date": "2026-11-05", "status": "verified", "reason": NSNull(),
            "count": 3, "agents": [["agent": "hestia", "count": 2]], "unhinted_count": 1, "items": [item]]
        let month: [String: Any] = ["from_date": "2026-11-01", "to_date": "2026-11-05", "status": "unverified",
            "reason": "audit_window_short", "count": NSNull(), "agents": [], "unhinted_count": NSNull(), "items": []]
        let anomalies: [String: Any] = [
            "status": "verified", "reason": NSNull(), "observed_at": "2026-11-04T06:00:00Z", "since": "2026-10-28T06:00:00Z",
            "window_days": 7, "enforced_since": NSNull(), "repositories": [],
            "unrecorded_merges": ["count": 0, "items": []], "unenforced_merges": ["count": 3, "items": []],
            "direct_commits": ["count": 0, "items": []],
            "unregistered_pull_requests": ["week": week, "month": month]]
        let doc = try document { $0["pull_request_anomalies"] = anomalies }
        let parsed = try XCTUnwrap(doc.pullRequestAnomalies)
        let thisWeek = try XCTUnwrap(parsed.unregistered(from: "2026-11-02", to: "2026-11-05"))
        XCTAssertEqual(thisWeek.tileText, "另 3 个未登记")
        // The tile opens the list: number and title, no unverified branch hints.
        XCTAssertEqual(thisWeek.items.first?.line, "Oikos #189 · Publish")
        // Unknown is never zero: no tile text, and the line says why.
        let thisMonth = try XCTUnwrap(parsed.unregistered(from: "2026-11-01", to: "2026-11-05"))
        XCTAssertNil(thisMonth.knownCount)
        XCTAssertNil(thisMonth.tileText)
        // Hints that do not re-add are not shown as a count.
        var broken = week; broken["unhinted_count"] = 5
        var tampered = anomalies; tampered["unregistered_pull_requests"] = ["week": broken]
        let bad = try XCTUnwrap(try document { $0["pull_request_anomalies"] = tampered }.pullRequestAnomalies)
        XCTAssertNil(bad.unregistered(from: "2026-11-02", to: "2026-11-05")?.knownCount)
        XCTAssertNil(parsed.unregistered(from: "2026-11-04", to: "2026-11-05"))
        // The kernel PR count itself is untouched by the extension.
        XCTAssertEqual(doc.views.map(\.mergedPullRequestText), try document { _ in }.views.map(\.mergedPullRequestText))
    }

    // MARK: gzip transport (exporter sends it when the expanded carrier exceeds 1 MiB)

    private func gzip(_ data: Data) -> Data {
        var stream = z_stream()
        XCTAssertEqual(deflateInit2_(&stream, 9, Z_DEFLATED, 16 + MAX_WBITS, 8, Z_DEFAULT_STRATEGY,
                                     zlibVersion(), Int32(MemoryLayout<z_stream>.size)), Z_OK)
        defer { deflateEnd(&stream) }
        var input = [UInt8](data)
        var output = [UInt8](repeating: 0, count: Int(deflateBound(&stream, uLong(input.count))))
        let count = input.withUnsafeMutableBufferPointer { source in
            output.withUnsafeMutableBufferPointer { target in
                stream.next_in = source.baseAddress
                stream.avail_in = uInt(source.count)
                stream.next_out = target.baseAddress
                stream.avail_out = uInt(target.count)
                XCTAssertEqual(deflate(&stream, Z_FINISH), Z_STREAM_END)
                return target.count - Int(stream.avail_out)
            }
        }
        return Data(output.prefix(count))
    }

    private func transportSnapshot(
        _ edit: (inout [String: Any], Data) -> Void = { _, _ in }
    ) throws -> PulseSnapshot {
        let source = try JSONSerialization.jsonObject(with: fixtureData("cost-dashboard-v1")) as! [String: Any]
        let object = source["cost_dashboard"] as! [String: Any]
        let compressed = gzip(try JSONSerialization.data(withJSONObject: object))
        var carrier: [String: Any] = [:]
        for key in ["schema_version", "generated_at", "expires_at", "source_revision", "status", "sha256"] {
            carrier[key] = object[key]
        }
        carrier["compressed_dashboard"] = compressed.base64EncodedString()
        carrier["compressed_dashboard_sha256"] = CostDashboardCarrier.sha256Hex(compressed)
        edit(&carrier, compressed)
        var base = try JSONSerialization.jsonObject(with: fixtureData("ok-full")) as! [String: Any]
        base["cost_dashboard"] = carrier
        return try SnapshotDecoder().decode(JSONSerialization.data(withJSONObject: base))
    }

    private func withHash(_ carrier: inout [String: Any], _ compressed: Data) {
        carrier["compressed_dashboard"] = compressed.base64EncodedString()
        carrier["compressed_dashboard_sha256"] = CostDashboardCarrier.sha256Hex(compressed)
    }

    func testGzipTransportAndExpandedCarrierDecodeToTheSameDashboard() throws {
        let expanded = try document()
        XCTAssertEqual(try XCTUnwrap(transportSnapshot().costDashboard), expanded)
    }

    func testGzipTransportRefusesChangedHashExtraMemberExcessExpansionAndMetadata() throws {
        let cases: [(String, (inout [String: Any], Data) -> Void)] = [
            ("hash", { carrier, _ in carrier["compressed_dashboard_sha256"] = String(repeating: "0", count: 64) }),
            ("base64", { carrier, _ in carrier["compressed_dashboard"] = "%%" }),
            ("extra member", { carrier, compressed in self.withHash(&carrier, compressed + compressed) }),
            ("expansion", { carrier, _ in
                self.withHash(&carrier, self.gzip(Data(repeating: 0x20, count: CostDashboardCarrier.maxExpandedBytes + 1)))
            }),
            ("metadata", { carrier, _ in carrier["source_revision"] = String(repeating: "d", count: 40) }),
        ]
        for (name, edit) in cases {
            let snapshot = try transportSnapshot(edit)
            // A refused cost carrier leaves the rest of the snapshot intact.
            XCTAssertNil(snapshot.costDashboard, name)
            XCTAssertFalse(snapshot.capabilities.isEmpty, name)
        }
    }

    func testGunzipAcceptsPythonOutputAndBoundsExpansion() throws {
        // gzip.compress(b'{"a":1}\n', mtime=0) from CPython.
        let python = try XCTUnwrap(Data(base64Encoded: "H4sIAAAAAAAC/6tWSlSyMqzlAgBGo+h0CAAAAA=="))
        XCTAssertEqual(try CostDashboardCarrier.gunzip(python, limit: 8), Data("{\"a\":1}\n".utf8))
        XCTAssertThrowsError(try CostDashboardCarrier.gunzip(python, limit: 7)) { error in
            XCTAssertEqual(error as? CostDashboardCarrier.TransportError, .tooLarge)
        }
        XCTAssertThrowsError(try CostDashboardCarrier.gunzip(python.prefix(python.count - 1), limit: 8)) { error in
            XCTAssertEqual(error as? CostDashboardCarrier.TransportError, .stream)
        }
        var corrupted = python
        corrupted[corrupted.count - 6] ^= 1
        XCTAssertThrowsError(try CostDashboardCarrier.gunzip(corrupted, limit: 8)) { error in
            XCTAssertEqual(error as? CostDashboardCarrier.TransportError, .stream)
        }
    }
}


extension CostDashboardTests {
    /// One Antigravity row per group expands to its reset times; without a reading one row states the reason.
    @MainActor func testAgyQuotaPanelShowsGroupsOrReason() async throws {
        let now = SnapshotDecoder.parseISO8601("2026-11-20T10:48:24Z")!
        func metrics(available: Bool) -> SnapshotMetrics {
            let rows: [[String: MetricScalar]] = [
                ["group": .string("Gemini Models"), "window": .string("weekly"), "remaining_fraction": .number(0.99),
                 "resets_at": .number(now.addingTimeInterval(6 * 86400).timeIntervalSince1970)],
                ["group": .string("Gemini 4 Argon"), "window": .string("weekly"), "remaining_fraction": .number(1),
                 "resets_at": .number(now.addingTimeInterval(6 * 86400).timeIntervalSince1970)],
            ]
            return SnapshotMetrics([Metric(id: MetricID.agyQuota, capabilityID: "s1.request_trace_capture",
                status: available ? .available : .unknown, value: available ? .rows(rows) : .null, unit: "buckets",
                window: "current", quality: available ? .validated : .insufficient,
                scope: "agy account quota groups; not per-agent cost", observedAt: now.addingTimeInterval(-600),
                reason: available ? nil : "agy_command_failed")])
        }
        for (name, unavailable) in [("available", false), ("command-failed", true)] {
            let relay = RelayViewModel(metrics: metrics(available: !unavailable), hasSnapshot: true, at: now)
            let context = DashboardStatusContext(authority: GlobalAuthorityViewModel(projection: nil), relay: relay,
                harness: HarnessViewModel(metrics: SnapshotMetrics([]), hasSnapshot: true), health: .ok, incidents: [],
                observedAt: now, runtimeObservations: [now])
            let view = CostDashboardView(document: nil, now: now, initialAgyQuotaExpanded: true,
                                         tablePreferences: nil, statusContext: context)
            let host = NSHostingView(rootView: ScrollView { view.padding(14) }.frame(width: 420, height: 700))
            let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 420, height: 700), styleMask: [.titled],
                                  backing: .buffered, defer: false)
            window.contentView = host; window.orderFront(nil)
            defer { window.orderOut(nil) }
            try await Task.sleep(nanoseconds: 150_000_000); host.layoutSubtreeIfNeeded()
            func ids(_ v: NSView) -> [String] { [v.identifier?.rawValue].compactMap { $0 } + v.subviews.flatMap(ids) }
            let found = Set(ids(host))
            XCTAssertTrue(found.contains("dashboard-agy-quota"), name)
            XCTAssertTrue(found.contains("agy-quota-observed-detail"), name)
            XCTAssertEqual(found.contains("dashboard-agy-quota-Gemini"), !unavailable, name)
            XCTAssertEqual(found.contains("dashboard-agy-quota-Argon"), !unavailable, name)
            XCTAssertEqual(found.contains("agy-quota-weekly-reset-detail"), !unavailable, name)
            XCTAssertEqual(found.contains("agy-quota-unavailable"), unavailable, name)
            if let folder = Bundle.main.object(forInfoDictionaryKey: "PulseTestRenderDirectory") as? String,
               !folder.isEmpty, let image = host.bitmapImageRepForCachingDisplay(in: host.bounds) {
                host.cacheDisplay(in: host.bounds, to: image)
                try image.representation(using: .png, properties: [:])?.write(to: URL(fileURLWithPath: folder)
                    .appendingPathComponent("agy-quota-\(name)-420.png"))
            }
        }
    }
}


/// Current, all-ok Oikos resource readings sampled a minute before `now`, from the shared resource table template.
func currentOikosResources(now: Date) throws -> OikosPlatformViewModel {
    let url = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
        .appendingPathComponent("exporter/tests/fixtures/resource-evidence-cases.json")
    let table = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: url)) as? [String: Any])
    let template = try XCTUnwrap(table["template"] as? [[String: Any]])
    let formatter = ISO8601DateFormatter()
    let sampled = now.addingTimeInterval(-60)
    let stamps = ["observed_at": formatter.string(from: sampled), "expires_at": formatter.string(from: sampled.addingTimeInterval(1200))]
    let rows: [[String: MetricScalar]] = template.map { row in
        row.merging(stamps) { $1 }.mapValues { value -> MetricScalar in
            switch value {
            case let text as String: return .string(text)
            case let number as NSNumber: return .number(number.doubleValue)
            default: return .null
            }
        }
    }
    let metric = Metric(id: "oikos.platform.nodes", capabilityID: "oikos.platform_health", status: .available,
                        value: .rows(rows), unit: "nodes", window: "current", quality: .validated, scope: "test", observedAt: sampled)
    let model = OikosPlatformViewModel(metrics: SnapshotMetrics([metric]), now: now)
    XCTAssertEqual(model.evidence, .current)
    return model
}

/// 五无 guards for the 产出与成本 presentation: one row per Agent × WI, one name rule,
/// no internal value or hash in what a person reads.
extension CostDashboardTests {
    private func part(_ agent: String, _ wi: String, entry: String, model: String, amount: String?, events: Int = 2,
                      reasons: [String] = []) -> CostQueryGroup {
        let cost = QueryMachineCost(machineCashUsd: reasons.isEmpty ? amount : nil,
                                    partialMachineCashUsd: reasons.isEmpty ? nil : amount,
                                    cashBasis: "openrouter_standard_token_cash", reasons: reasons, unpriced: [])
        let tokens = ["uncached_input": CostTokenQuantity(known: 10, unknownEventCount: 0),
                      "output": CostTokenQuantity(known: 5, unknownEventCount: 0)]
        return CostQueryGroup(key: ["tenant": "owner", "agent": agent, "wi": wi, "entrypoint": entry,
                                    "node": events == 0 ? "not_applicable" : "ownermac",
                                    "runtime": events == 0 ? "not_applicable" : "cc", "model": model],
                              cost: cost, usage: CostGroupUsage(tokens: events == 0 ? [:] : tokens, eventCount: events,
                                                                knownTotalTokens: events == 0 ? nil : 15))
    }

    func testOneRowPerAgentAndWorkItemKeepsTotalsAndCountsEachOutputOnce() throws {
        let wi = "wi_20261015_418", ref = "ccf1_" + String(repeating: "a", count: 64)
        let outcome = WIOutcomeReferences(status: "complete", count: 1, knownCount: 1, refs: [ref],
                                          metricScope: "wi_reference_not_runtime_allocation")
        let prs = CostRowPullRequests(count: 5, item: nil)
        var rows = [part("hestia", wi, entry: "telegram", model: "claude-opus-5-5", amount: "61.58"),
                    part("hestia", wi, entry: "codex_app", model: "gpt-6.2-sol", amount: "10.15"),
                    part("hestia", wi, entry: "telegram", model: "claude-fable-5-2", amount: "3", reasons: ["attribution_unknown"]),
                    part("hestia", wi, entry: "not_applicable", model: "not_applicable", amount: nil, events: 0,
                         reasons: ["usage_receipt_unavailable"]),
                    part("pulse", wi, entry: "telegram", model: "claude-opus-5-5", amount: "1"),
                    part("pulse", "none", entry: "automation", model: "claude-opus-5-5", amount: "2")]
        for index in rows.indices where rows[index].key["wi"] == wi {
            rows[index].pullRequests = prs
            if index == 3 { rows[index].outcomes = outcome }
        }
        let merged = CostTableSelection().rows(rows)
        // Each Agent × WI once; the split never repeats a row.
        let keys = merged.map { [$0.key["tenant"], $0.key["agent"], $0.key["wi"]].compactMap { $0 }.joined(separator: "|") }
        XCTAssertEqual(keys.count, Set(keys).count)
        XCTAssertEqual(merged.count, 3)
        // Amounts add up to the published rows; the total does not change.
        let partsTotal = rows.compactMap(\.cost.amount).reduce(0, +)
        XCTAssertEqual(merged.compactMap(\.cost.amount).reduce(0, +), partsTotal)
        let hestia = try XCTUnwrap(merged.first { $0.key["agent"] == "hestia" })
        XCTAssertEqual(hestia.cost.amount, Decimal(string: "74.73"))
        XCTAssertEqual(CostTableColumn.amount.text(hestia), "$74.73")
        XCTAssertTrue(hestia.cost.hasAnomaly, "A part's reason stays on the merged row")
        XCTAssertEqual(hestia.usage?.eventCount, 6)
        XCTAssertEqual(hestia.usage?.tokens["output"]?.known, 15)
        // PRs and outcomes once per WI: the other Agent's row of the same WI does not repeat the PRs.
        XCTAssertEqual(hestia.outputText, "5 个 PR · 1 项成果")
        let pulse = try XCTUnwrap(merged.first { $0.key["agent"] == "pulse" && $0.key["wi"] == wi })
        XCTAssertEqual(pulse.outputShownOn, "Hestia")
        XCTAssertEqual(pulse.outputText, "—")
        XCTAssertEqual(merged.compactMap(\.outputCount).reduce(0, +), 5)
        // The split is in the row: the columns summarise, the expansion lists the parts with usage.
        XCTAssertEqual(CostTableColumn.entrypoint.text(hestia), "Telegram 等 2 种")
        XCTAssertEqual(CostTableColumn.model.text(hestia), "claude-opus-5-5 等 3 种")
        XCTAssertEqual(hestia.usageParts.count, 3)
        XCTAssertEqual(CostTableColumn.agent.text(hestia), "Hestia")
        // A split-column filter picks published rows before merging; the merged row keeps its identity.
        var selection = CostTableSelection(); selection.filters[.model] = "fable"
        let fable = selection.rows(rows)
        XCTAssertEqual(fable.map(\.id), [hestia.id])
        XCTAssertEqual(fable.first?.cost.amount, Decimal(3))
        // Merged rows merge to themselves.
        XCTAssertEqual(CostTableSelection().rows(merged).map(\.id), merged.map(\.id))
        // A WI with only an outcome this period shows no amount and no usage warning.
        let onlyOutcome = CostTableSelection().rows([rows[3]])
        XCTAssertEqual(CostTableColumn.amount.text(try XCTUnwrap(onlyOutcome.first)), "—")
        XCTAssertEqual(onlyOutcome.first?.outputText, "5 个 PR · 1 项成果")
    }

    func testAgentNamesFollowOneRule() {
        XCTAssertEqual(["hestia", "amanda", "vigil", "pulse", "bb", "steward"].map(StatsFormat.agentName),
                       ["Hestia", "Amanda", "Vigil", "Pulse", "BB", "Steward"])
        let cost = QueryMachineCost(machineCashUsd: "1", partialMachineCashUsd: nil,
                                    cashBasis: "openrouter_standard_token_cash", reasons: [], unpriced: [])
        for id in ["pulse", "aki", "hestia", "duke", "amanda", "ken", "marsh", "steward", "vigil", "emi", "bb", "asobi"] {
            XCTAssertEqual(CostQueryGroup(key: ["agent": id], cost: cost).title, StatsFormat.agentName(id))
        }
        XCTAssertEqual(CostQueryGroup(key: ["agent": "unassigned"], cost: cost).title, "Agent 未识别")
    }

    func testPeriodIncludesBothEndsUpToThePublicationDay() {
        func view(_ from: String, _ to: String) -> CostQueryView {
            var copy = dashboardView(QueryMachineCost(machineCashUsd: "1", partialMachineCashUsd: nil,
                                                      cashBasis: "openrouter_standard_token_cash", reasons: [], unpriced: []))
            copy = CostQueryView(period: copy.period, dimension: copy.dimension, sourceSchema: copy.sourceSchema,
                                 query: CostQueryScope(fromDate: from, toDate: to, timezone: "Asia/Shanghai",
                                                       scope: copy.query.scope, groupBy: copy.query.groupBy, watermark: 1),
                                 watermark: 1, recordedAt: ISO8601DateFormatter().date(from: "2026-11-27T09:50:44Z"),
                                 catalogSha256: nil, catalogObservedAt: nil, reportSha256: copy.reportSha256,
                                 summary: copy.summary, groups: [])
            return copy
        }
        // The publisher ends each period the day after the publication day; the ledger entry
        // time (here 11-27 09:50Z) is not the period's end.
        XCTAssertEqual(view("2026-11-27", "2026-11-28").periodText, "11-27")
        XCTAssertEqual(view("2026-11-23", "2026-11-28").periodText, "11-23 — 11-27")
        XCTAssertEqual(view("2026-11-01", "2026-11-28").periodText, "11-01 — 11-27")
        // activity-many: published 09-16, query to 09-17 (exclusive), entries booked 09-14.
        var replay = view("2026-09-14", "2026-09-17")
        replay = CostQueryView(period: replay.period, dimension: replay.dimension, sourceSchema: replay.sourceSchema,
                               query: replay.query, watermark: 1,
                               recordedAt: ISO8601DateFormatter().date(from: "2026-09-14T03:00:00Z"),
                               catalogSha256: nil, catalogObservedAt: nil, reportSha256: replay.reportSha256,
                               summary: replay.summary, groups: [])
        XCTAssertEqual(replay.periodText, "09-14 — 09-16")
        XCTAssertEqual(view("2026-09-01", "2026-09-17").periodText, "09-01 — 09-16")
    }

    func testIncompleteTotalSaysItIsThePricedPartAsTheFullWindowDoes() {
        let partial = QueryMachineCost(machineCashUsd: nil, partialMachineCashUsd: "310.39",
                                       cashBasis: "openrouter_standard_token_cash",
                                       reasons: ["attribution_unknown", "incomplete_price_or_quantity"],
                                       unpriced: [CostUnpriced(factRef: "ccf1_x", reason: "price_unavailable")],
                                       pricedMachineCashUsd: "310.39", pricedEventCount: 2)
        let view = dashboardView(partial, events: 3)
        XCTAssertEqual(view.totalCompletenessText, "已计价部分")
        XCTAssertEqual(CostQueryView.totalCostNote(completeness: view.totalCompletenessText, adjustment: nil, retained: nil),
                       "按 API 报价折算 · 已计价部分")
        let complete = dashboardView(QueryMachineCost(machineCashUsd: "1", partialMachineCashUsd: nil,
                                                      cashBasis: "openrouter_standard_token_cash", reasons: [], unpriced: []))
        XCTAssertNil(complete.totalCompletenessText)
    }

    /// N3: usage without a WI is still fully priced; only a cost reason makes the amount a priced part.
    @MainActor
    func testAttributionReasonAloneLeavesTheAmountComplete() async throws {
        let unlinked = QueryMachineCost(machineCashUsd: nil, partialMachineCashUsd: "15.37",
                                        cashBasis: "openrouter_standard_token_cash", reasons: ["attribution_unknown"],
                                        unpriced: [], pricedMachineCashUsd: "15.37", pricedEventCount: 3)
        XCTAssertFalse(unlinked.amountIsIncomplete)
        XCTAssertNil(unlinked.partialText)
        XCTAssertEqual(unlinked.amount, Decimal(string: "15.37"))
        let view = dashboardView(unlinked, events: 3)
        XCTAssertNil(view.totalCompletenessText)
        let row = CostQueryGroup(key: ["agent": "amanda", "wi": "unassigned", "entrypoint": "telegram", "node": "ownermac",
                                       "runtime": "cc", "model": "claude-opus-5-5"], cost: unlinked,
                                 usage: CostGroupUsage(tokens: [:], eventCount: 3, knownTotalTokens: 30))
        let texts = try await renderedTexts(CostRecordDetail(row: row, view: dashboardView(unlinked, events: 3, groups: [row]),
                                                             onClose: {}))
        XCTAssertFalse(texts.contains { $0.contains("完整成本未知") || $0.contains("已计价部分") }, texts.joined(separator: "\n"))
        // A cost reason beside it still makes the amount a priced part.
        let unpriced = QueryMachineCost(machineCashUsd: nil, partialMachineCashUsd: "15.37",
                                    cashBasis: "openrouter_standard_token_cash",
                                    reasons: ["attribution_unknown", "incomplete_price_or_quantity"],
                                    unpriced: [CostUnpriced(factRef: "ccf1_x", reason: "price_unavailable")],
                                    pricedMachineCashUsd: "15.37", pricedEventCount: 2)
        XCTAssertTrue(unpriced.amountIsIncomplete)
        XCTAssertEqual(unpriced.partialText, "金额为已计价部分，完整成本未知")
        // Only a proof gap besides the attribution reason: completeness unproved, not a priced part.
        var gap = QueryMachineCost(machineCashUsd: nil, partialMachineCashUsd: "15.37",
                                   cashBasis: "openrouter_standard_token_cash",
                                   reasons: ["attribution_unknown", "source_coverage_unknown"], unpriced: [],
                                   pricedMachineCashUsd: "15.37", pricedEventCount: 3)
        gap.anomalies = ["attribution_unknown"]; gap.proofGaps = ["source_coverage_unknown"]
        XCTAssertEqual(dashboardView(gap, events: 3).totalCompletenessText, "完整性未证明")
    }

    /// The App and the pulse_stats query judge one publication's completeness alike:
    /// `test_query.py` runs the query on the same table and expects the same verdicts.
    /// A collection backlog marks the whole table (banner and 未收齐 total), so every row,
    /// group, filtered total, parent-WI family total and PR cost is the collected part with it.
    @MainActor
    func testCompletenessMatchesThePulseStatsQueryOnTheSharedTable() async throws {
        let url = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("exporter/tests/fixtures/cost-completeness-cases.json")
        let table = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: url)) as? [String: Any])
        let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
        decoder.dateDecodingStrategy = .custom { decoder in
            let value = try decoder.singleValueContainer().decode(String.self)
            guard let date = SnapshotDecoder.parseISO8601(value) else {
                throw DecodingError.dataCorrupted(.init(codingPath: decoder.codingPath, debugDescription: value))
            }
            return date
        }
        func decode<T: Decodable>(_ type: T.Type, _ value: Any) throws -> T {
            try decoder.decode(type, from: JSONSerialization.data(withJSONObject: value))
        }
        for item in try XCTUnwrap(table["cases"] as? [[String: Any]]) {
            let name = item["name"] as? String ?? "?"
            let backlog = try (item["collection_backlog"] as? [String: Any]).map { try decode(CollectionBacklog.self, $0) }
            let workItems = try decode([CostWorkItem].self, try XCTUnwrap(item["work_items"]))
            // As CostDashboardDocument.activityView hands the view to both reading surfaces.
            let view = try decode(CostQueryView.self, try XCTUnwrap(item["view"]))
                .naming(workItems, collectionBacklog: backlog)
            let collected = backlog == nil
            XCTAssertTrue(view.summary.cost.isValid, name)
            XCTAssertNotNil(view.totalCostAmount, name)
            XCTAssertEqual(collected && !view.summary.cost.amountIsIncomplete, item["summary_complete"] as? Bool, name)
            XCTAssertEqual(view.totalCompletenessText, item["total_note"] as? String, name)
            XCTAssertEqual(view.totalLine(collectionBacklog: backlog), item["total_line"] as? String, name)
            let rows = try XCTUnwrap(item["rows_complete"] as? [Bool])
            XCTAssertEqual(view.groups.map { collected && !$0.cost.amountIsIncomplete }, rows, name)
            if collected { XCTAssertEqual(view.groups.map { $0.cost.partialText == nil }, rows, name) }
            // Every row is one Agent's: the group and the Agent filter cover the same rows.
            XCTAssertEqual(rows.allSatisfy { $0 }, item["agent_complete"] as? Bool, name)
            XCTAssertEqual(rows.allSatisfy { $0 }, item["filtered_complete"] as? Bool, name)
            guard let family = item["family"] as? [String: Any] else { continue }
            let parent = try XCTUnwrap(view.groups.first { $0.key["wi"] == family["wi"] as? String }, name)
            XCTAssertEqual(parent.family?.text, family["text"] as? String, name)
            XCTAssertEqual(parent.pullRequests?.item?.costText, family["pull_request_cost_text"] as? String, name)
            let texts = try await renderedTexts(CostRecordDetail(row: parent, view: view, onClose: {}))
            for expected in [family["text"] as? String, family["pull_request_cost_text"] as? String].compactMap({ $0 }) {
                XCTAssertTrue(texts.contains { $0.contains(expected) }, name + "\n" + texts.joined(separator: "\n"))
            }
            if let note = family["row_note"] as? String {
                XCTAssertTrue(texts.contains(note), name)
            } else {
                XCTAssertFalse(texts.contains { $0.contains("未收齐") || $0.contains("已收部分") }, name)
            }
        }
    }

    /// Every string a person can read on the card, the full window and each row's detail.
    @MainActor
    private func visibleTexts(_ root: NSView) -> [String] {
        var out: [String] = []
        var seen = Set<ObjectIdentifier>()
        func text(_ value: Any?) -> String? {
            if let s = value as? String { return s }
            if let s = value as? NSAttributedString { return s.string }
            return nil
        }
        func walk(_ object: AnyObject, _ depth: Int) {
            guard depth < 120, seen.insert(ObjectIdentifier(object)).inserted else { return }
            if let view = object as? NSView, view.isHiddenOrHasHiddenAncestor { return }
            if let field = object as? NSTextField { out.append(field.stringValue) }
            if let button = object as? NSButton { out.append(button.title) }
            if let element = object as? NSObject {
                for key in ["accessibilityLabel", "accessibilityValue", "accessibilityTitle"]
                where element.responds(to: NSSelectorFromString(key)) {
                    if let s = text(element.value(forKey: key)) { out.append(s) }
                }
                if element.responds(to: NSSelectorFromString("accessibilityChildren")),
                   let children = element.value(forKey: "accessibilityChildren") as? [Any] {
                    children.forEach { walk($0 as AnyObject, depth + 1) }
                }
            }
            (object as? NSView)?.subviews.forEach { walk($0, depth + 1) }
        }
        walk(root, 0)
        return out.filter { !$0.isEmpty }
    }

    @MainActor
    func testNoInternalValueOrHashReachesAnyVisibleText() async throws {
        NSApp.accessibilitySetValue(true, forAttribute: NSAccessibility.Attribute(rawValue: "AXEnhancedUserInterface"))
        let forbidden = try NSRegularExpression(pattern:
            "not_applicable|ccf1_|" + Self.hexFragment + Self.runtimeIDFragment
            + #"|\bunassigned\b|\bundeclared\b|\bautomation\b|结束日不含|不含结束日|全平台 · 已登记活动|分支前缀|关卡尚未强制|：$"#
            + "|水位|持有补充|精确标准金额|USD [0-9]")
        let inputs = try replays()
        for name in ["outcome-dashboard", "activity-many", "activity-today", "stage-outputs"] {
            let doc = try XCTUnwrap(inputs[name]?.document)
            for period in CostPeriod.allCases {
                guard let view = doc.activityView(period: period, at: doc.generatedAt) else { continue }
                let rows = CostTableSelection().rows(view.presentationRows)
                var hosts: [NSView] = [
                    NSHostingView(rootView: CostDashboardView(document: doc, now: doc.generatedAt, initialPeriod: period,
                                                              tablePreferences: nil).frame(width: 420)),
                    NSHostingView(rootView: CostStatisticsDetail(document: doc, view: view, refresh: nil, now: doc.generatedAt)
                        .frame(width: 900))]
                hosts += rows.map { NSHostingView(rootView: CostRecordDetail(row: $0, view: view, onClose: {}).frame(width: 900)) }
                let table = CostGridContainer(frame: NSRect(x: 0, y: 0, width: 1200, height: 600))
                let coordinator = CostActivityTable.Coordinator(preferences: nil)
                coordinator.connect(table); coordinator.update(view.presentationRows, scope: name + period.rawValue)
                hosts.append(table)
                for host in hosts {
                    host.frame = NSRect(x: 0, y: 0, width: host.frame.width == 0 ? 900 : host.frame.width, height: 2400)
                    host.layoutSubtreeIfNeeded()
                }
                try await Task.sleep(nanoseconds: 120_000_000)
                var texts: [String] = []
                for host in hosts { host.layoutSubtreeIfNeeded(); texts += visibleTexts(host) }
                for row in 0..<table.table.numberOfRows {
                    for column in 0..<table.table.numberOfColumns {
                        if let cell = table.table.view(atColumn: column, row: row, makeIfNecessary: true) { texts += visibleTexts(cell) }
                    }
                }
                XCTAssertFalse(texts.isEmpty, name)
                for text in texts {
                    let range = NSRange(text.startIndex..., in: text)
                    XCTAssertNil(forbidden.firstMatch(in: text, range: range), "\(name) \(period): \(text)")
                }
            }
        }
    }

    /// A runtime id the meter publishes, standing alone (a model name such as gpt-5-codex is not one).
    static let runtimeIDFragment = "|(?<![0-9A-Za-z_.:-])(?:" + CostRuntime.titles.keys.sorted().joined(separator: "|")
        + ")(?![0-9A-Za-z_.:-])"

    /// Every published runtime id reads as its product name in the table, the detail and the subcall chain.
    @MainActor
    func testEveryRuntimeIdReadsAsItsProductName() async throws {
        XCTAssertEqual(CostRuntime.titles, ["codex": "Codex", "cc": "Claude Code", "cc_sdk": "Claude Code SDK",
                                            "pi": "Pi", "agy": "Antigravity"])
        let cost = QueryMachineCost(machineCashUsd: "1", partialMachineCashUsd: nil,
                                    cashBasis: "openrouter_standard_token_cash", reasons: [], unpriced: [])
        let rows = CostRuntime.titles.keys.sorted().map { runtime in
            CostQueryGroup(key: ["agent": "pulse", "wi": "wi_20261120_666", "entrypoint": "feishu", "node": "oracle",
                                 "runtime": runtime, "model": "gemini-4-neon-high"], cost: cost,
                           usage: CostGroupUsage(tokens: [:], eventCount: 1, knownTotalTokens: 1))
        }
        for row in rows {
            XCTAssertEqual(CostTableColumn.runtime.text(row), CostRuntime.titles[row.key["runtime"]!])
        }
        XCTAssertEqual(CostRuntime.title("future_runtime"), "future_runtime")
        let call = CostRuntimeSubcall(parentScopeRef: "ccf1_" + String(repeating: "a", count: 64),
            childScopeRef: "ccf1_" + String(repeating: "b", count: 64),
            callRef: "ccf1_" + String(repeating: "c", count: 64), parentRuntime: "cc",
            childRuntime: "agy", basis: "native_tool_result", eventCount: 1)
        XCTAssertTrue(call.isValid)
        XCTAssertEqual(call.chain, "Claude Code → Antigravity")
        let view = dashboardView(cost, events: rows.count, groups: rows)
        let forbidden = try NSRegularExpression(pattern: String(Self.runtimeIDFragment.dropFirst()))
        var texts: [String] = []
        for row in CostTableSelection().rows(view.presentationRows) {
            texts += try await renderedTexts(CostRecordDetail(row: row, view: view, onClose: {}))
        }
        XCTAssertFalse(texts.isEmpty)
        for text in texts {
            XCTAssertNil(forbidden.firstMatch(in: text, range: NSRange(text.startIndex..., in: text)), text)
        }
        XCTAssertTrue(texts.contains { $0.contains("Antigravity") }, texts.joined(separator: "\n"))
    }

    /// N4: a WI summary that only repeats the title is not shown twice.
    @MainActor
    func testWorkItemSummaryEqualToTitleIsNotRepeated() async throws {
        let cost = QueryMachineCost(machineCashUsd: "1", partialMachineCashUsd: nil,
                                    cashBasis: "openrouter_standard_token_cash", reasons: [], unpriced: [])
        var row = CostQueryGroup(key: ["agent": "pulse", "wi": "wi_20261030_991", "entrypoint": "feishu", "node": "oracle",
                                       "runtime": "cc", "model": "claude-opus-5-5"], cost: cost,
                                 usage: CostGroupUsage(tokens: [:], eventCount: 1, knownTotalTokens: 1))
        row.workItem = CostWorkItem(id: "wi_20261030_991", title: "Stats 五个板块验收", summary: " Stats 五个板块验收 ",
                                    status: "in_progress")
        XCTAssertNil(row.detailSummary)
        let view = dashboardView(cost, events: 1, groups: [row])
        let repeated = try await renderedTexts(CostRecordDetail(row: row, view: view, onClose: {}))
        var bare = row
        bare.workItem = CostWorkItem(id: "wi_20261030_991", title: "Stats 五个板块验收", summary: nil, status: "in_progress")
        let alone = try await renderedTexts(CostRecordDetail(row: bare, view: view, onClose: {}))
        XCTAssertEqual(repeated.filter { $0.contains("Stats 五个板块验收") }.count,
                       alone.filter { $0.contains("Stats 五个板块验收") }.count, repeated.joined(separator: "\n"))
        row.workItem = CostWorkItem(id: "wi_20261030_991", title: "Stats 五个板块验收", summary: "逐板块过 AC-6、AC-7",
                                    status: "in_progress")
        XCTAssertEqual(row.detailSummary, "逐板块过 AC-6、AC-7")
    }

    /// N5: the row's evidence names the period, the tokens and the price list, not ledger
    /// watermarks, exact amounts or attribution layer names; the query keeps those.
    @MainActor
    func testRowEvidenceShowsNoForensicFields() async throws {
        var cost = QueryMachineCost(machineCashUsd: "55.3916236", partialMachineCashUsd: nil,
                                    cashBasis: "openrouter_standard_token_cash", reasons: [], unpriced: [])
        cost.pricedMachineCashUsd = "55.3916236"; cost.pricedEventCount = 2
        var row = CostQueryGroup(key: ["agent": "pulse", "wi": "wi_20261030_991", "entrypoint": "feishu", "node": "oracle",
                                       "runtime": "cc", "model": "claude-opus-5-5"], cost: cost,
                                 usage: CostGroupUsage(tokens: ["output": CostTokenQuantity(known: 5, unknownEventCount: 0)],
                                                       eventCount: 2, knownTotalTokens: 5))
        row.attribution = CostAttribution(sources: [
            "declared": CostAttributionSource(eventCount: 1, pricedMachineCashUsd: "50"),
            "holder_supplement": CostAttributionSource(eventCount: 1, pricedMachineCashUsd: "5.3916236")])
        let view = dashboardView(cost, events: 2, groups: [row])
        XCTAssertEqual(view.watermark, 1)
        XCTAssertEqual(row.cost.exactAmount, "55.3916236", "The exact amount stays in the query")
        let texts = try await renderedTexts(CostRecordDetail(row: row, view: view, showsEvidence: true, onClose: {}))
        XCTAssertTrue(texts.contains { $0.hasPrefix("期间 ") }, texts.joined(separator: "\n"))
        // The holder supplement is told once, by the ● sentence; 归属方式 keeps the other layers.
        XCTAssertTrue(texts.contains { $0.contains("其中 1 条用量按该会话写入内核的 WI 归入") }, texts.joined(separator: "\n"))
        XCTAssertTrue(texts.contains("归属方式：声明 1 条"), texts.joined(separator: "\n"))
        XCTAssertFalse(texts.contains { $0.contains("按会话写入归入") }, texts.joined(separator: "\n"))
        // F9 (walkthrough 12-03): the price catalog time is the same on every row; it is told once,
        // as 价格目录 under 统计详情 › 技术凭据.
        XCTAssertFalse(texts.contains { $0.contains("价表") || $0.contains("价格目录") }, texts.joined(separator: "\n"))
        let forbidden = try NSRegularExpression(pattern: "水位|持有补充|精确标准金额|USD [0-9]|55\\.3916236")
        for text in texts {
            XCTAssertNil(forbidden.firstMatch(in: text, range: NSRange(text.startIndex..., in: text)), text)
        }
    }

    /// N6: an outcome-only row says once that no PR merged, and its "—" amount is not an anomaly.
    @MainActor
    func testOutcomeOnlyRowSaysNoPullRequestOnceAndItsDashIsPlain() async throws {
        var only = part("emi", "wi_20261121_002", entry: "not_applicable", model: "not_applicable", amount: nil, events: 0,
                        reasons: ["no_usage_observations"])
        only.pullRequests = CostRowPullRequests(count: 0, item: nil)
        only.outcomes = WIOutcomeReferences(status: "complete", count: 1, knownCount: 1,
                                            refs: ["ccf1_" + String(repeating: "e", count: 64)],
                                            metricScope: "wi_reference_not_runtime_allocation")
        let row = try XCTUnwrap(CostTableSelection().rows([only]).first)
        XCTAssertEqual(row.outputText, "1 项成果")
        XCTAssertEqual(CostTableColumn.amount.text(row), "—")
        XCTAssertTrue(row.cost.hasAnomaly)
        XCTAssertFalse(row.amountNeedsAttention)
        let used = part("emi", "wi_20261121_002", entry: "telegram", model: "claude-opus-5-5", amount: "3",
                        reasons: ["incomplete_price_or_quantity"])
        XCTAssertTrue(used.amountNeedsAttention)
        let view = dashboardView(only.cost, events: 0, groups: [only])
        let texts = try await renderedTexts(CostRecordDetail(row: row, view: view, onClose: {}))
        XCTAssertFalse(texts.contains { $0.contains("合并 PR 0 个") }, texts.joined(separator: "\n"))
        XCTAssertTrue(texts.contains { $0.contains("本期没有经内核合并的 PR") }, texts.joined(separator: "\n"))
    }

    /// A hexadecimal run of any length from 7, with a letter: a commit SHA or its abbreviation.
    static let hexFragment = #"(?<![0-9A-Za-z_])(?=[0-9a-f]*[a-f])[0-9a-f]{7,}(?![0-9A-Za-z_])"#

    /// The texts a person can read in a rendered view.
    @MainActor
    private func renderedTexts<V: View>(_ view: V, width: CGFloat = 900) async throws -> [String] {
        NSApp.accessibilitySetValue(true, forAttribute: NSAccessibility.Attribute(rawValue: "AXEnhancedUserInterface"))
        let host = NSHostingView(rootView: view.frame(width: width))
        host.frame = NSRect(x: 0, y: 0, width: width, height: 2400)
        host.layoutSubtreeIfNeeded()
        try await Task.sleep(nanoseconds: 150_000_000)
        host.layoutSubtreeIfNeeded()
        return visibleTexts(host)
    }

    /// P1-1: a part withheld for a join conflict does not erase the other parts' priced amount.
    func testMergedRowKeepsThePricedPartBesideAJoinConflict() throws {
        let wi = "wi_20261019_001"
        let priced = part("hestia", wi, entry: "telegram", model: "claude-opus-5-5", amount: "12")
        let conflict = part("hestia", wi, entry: "codex_app", model: "gpt-6.2-sol", amount: nil, reasons: ["join_conflict"])
        let other = part("pulse", "wi_20261019_002", entry: "telegram", model: "claude-opus-5-5", amount: "5")
        let rows = CostTableSelection().rows([priced, conflict, other])
        let row = try XCTUnwrap(rows.first { $0.key["agent"] == "hestia" })
        XCTAssertTrue(row.cost.isValid)
        XCTAssertEqual(row.cost.amount, Decimal(12))
        XCTAssertEqual(CostTableColumn.amount.text(row), "$12.00")
        XCTAssertTrue(row.cost.hasAnomaly, "The conflict stays a reason of the merged row")
        XCTAssertEqual(row.cost.partialText, "金额为已计价部分，完整成本未知；另有 1 组用量因来源冲突未计金额")
        // The split lists the conflict part on its own.
        XCTAssertEqual(row.usageParts.map { CostTableColumn.amount.text($0) }, ["$12.00", "冲突"])
        // The priced part sorts and filters with the known amounts.
        var selection = CostTableSelection(); selection.filters[.amount] = ">=10"
        XCTAssertEqual(selection.rows([priced, conflict, other]).map(\.id), [row.id])
        selection = CostTableSelection(); selection.ascending = true
        XCTAssertEqual(selection.rows([priced, conflict, other]).map { $0.key["agent"] }, ["pulse", "hestia"])
        // Only conflict parts: no amount.
        let both = try XCTUnwrap(CostTableSelection().rows([conflict, part("hestia", wi, entry: "feishu", model: "m",
                                                                           amount: nil, reasons: ["join_conflict"])]).first)
        XCTAssertNil(both.cost.amount)
        XCTAssertEqual(CostTableColumn.amount.text(both), "冲突")
        // A published row still withholds its whole amount on a join conflict; the merge mark is never decoded.
        let published = QueryMachineCost(machineCashUsd: nil, partialMachineCashUsd: "12",
                                         cashBasis: "openrouter_standard_token_cash", reasons: ["join_conflict"], unpriced: [])
        XCTAssertFalse(published.isValid)
        let json = #"{"machine_cash_usd":null,"partial_machine_cash_usd":"12","cash_basis":"openrouter_standard_token_cash","reasons":["join_conflict"],"unpriced":[],"withheld_conflict_parts":2}"#
        let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
        let decoded = try decoder.decode(QueryMachineCost.self, from: Data(json.utf8))
        XCTAssertEqual(decoded.withheldConflictParts, 0)
        XCTAssertFalse(decoded.isValid)
    }

    private func outcomeItem(_ ref: String, _ wi: String, _ status: String, responsible: String = "hestia") -> WIOutcomeItem {
        WIOutcomeItem(outcomeRef: ref, factRef: "f-" + ref, wi: wi, responsible: responsible, status: status,
                      counted: status != "unknown", occurredAt: SnapshotDecoder.parseISO8601("2026-10-19T02:00:00Z"),
                      candidateRef: "c", artifactRef: "a", acceptanceRef: "r", reviewDecisions: [], reviewRefs: [],
                      evidenceRefs: [], title: "成果 " + ref, summary: nil)
    }

    private func outcomeRefs(_ refs: [String], status: String = "complete", count: Int? = -1) -> WIOutcomeReferences {
        WIOutcomeReferences(status: status, count: count == -1 ? refs.count : count, knownCount: refs.count, refs: refs,
                            metricScope: "wi_reference_not_runtime_allocation")
    }

    /// P1-2: each accepted outcome is shown once per WI; submitted and rejected ones are not output.
    func testOutcomesCountOncePerWorkItemAndOnlyWhenAccepted() throws {
        let wi = "wi_20261019_001", other = "wi_20261019_002"
        let items = [outcomeItem("o-accepted", wi, "accepted"), outcomeItem("o-submitted", wi, "submitted"),
                     outcomeItem("o-rejected", wi, "rejected"), outcomeItem("o-other", other, "submitted", responsible: "aki")]
        let refs = outcomeRefs(["o-accepted", "o-submitted", "o-rejected"])
        // The older publisher repeats the WI's deliveries on every executor's rows.
        var groups = [part("hestia", wi, entry: "telegram", model: "claude-opus-5-5", amount: "5"),
                      part("hestia", wi, entry: "codex_app", model: "gpt-6.2-sol", amount: "2"),
                      part("pulse", wi, entry: "telegram", model: "claude-opus-5-5", amount: "1")]
        for index in groups.indices { groups[index].outcomes = refs }
        var onlyOutcome = CostQueryGroup(key: ["tenant": "owner", "agent": "aki", "wi": other, "entrypoint": "not_applicable",
                                               "node": "not_applicable", "runtime": "not_applicable", "model": "not_applicable"],
            cost: QueryMachineCost(machineCashUsd: nil, partialMachineCashUsd: nil, cashBasis: "openrouter_standard_token_cash",
                                   reasons: ["no_usage_observations"], unpriced: []),
            usage: CostGroupUsage(tokens: [:], eventCount: 0, knownTotalTokens: nil))
        onlyOutcome.outcomes = outcomeRefs(["o-other"])
        var view = dashboardView(cost(partial: "8", priced: "8", count: 6), events: 6, groups: groups)
        view.outcomeOnlyGroups = [onlyOutcome]
        view.outcomes = WIOutcomeResult(status: "complete", count: 4, knownCount: 4, metricScope: "wi_outcomes_in_period",
                                        items: items, unallocatedRefs: [], conflictRefs: [], coverage: "complete")
        view.pullRequestOutputs = outputs([])
        XCTAssertNotNil(view.validOutcomes)
        let rows = CostTableSelection().rows(view.naming([]).presentationRows)
        XCTAssertEqual(rows.count, 2, "The WI with only a submitted outcome has no output row")
        let hestia = try XCTUnwrap(rows.first { $0.key["agent"] == "hestia" })
        let pulse = try XCTUnwrap(rows.first { $0.key["agent"] == "pulse" })
        XCTAssertEqual(hestia.outputText, "1 项成果")
        XCTAssertEqual(hestia.outcomes?.refs, ["o-accepted"])
        XCTAssertEqual(pulse.outputText, "—")
        XCTAssertEqual(pulse.outputShownOn, "Hestia")
        XCTAssertNil(pulse.outcomeCount)
        XCTAssertEqual(rows.compactMap(\.outcomeCount).reduce(0, +), 1)
        // Each Agent's record of the WI joins on its stable reference.
        let union = CostQueryGroup.mergedOutcomes([outcomeRefs(["a"]), outcomeRefs(["a", "b"]), nil])
        XCTAssertEqual(union?.refs, ["a", "b"])
        XCTAssertEqual(union?.count, 2)
        let unproven = CostQueryGroup.mergedOutcomes([outcomeRefs(["a"]), outcomeRefs([], status: "unavailable", count: nil)])
        XCTAssertNil(unproven?.count)
        XCTAssertEqual(unproven?.knownCount, 1)
    }

    /// P1-3: a missing or unproven Outcome record is unknown, never "none".
    @MainActor
    func testUnknownOutcomesAreNotCalledNoneAndVerifiedZeroIsSaid() async throws {
        let wi = "wi_20261019_001"
        var row = activityRow(wi); row.pullRequests = CostRowPullRequests(count: 0, item: nil)
        XCTAssertEqual(row.outputText, "0 个 PR · 成果未提供")
        XCTAssertEqual(row.outcomeAbsenceText, "成果未提供，不等于 0 项")
        row.outcomes = outcomeRefs([], status: "unavailable", count: nil)
        XCTAssertEqual(row.outputText, "0 个 PR · 成果未提供")
        XCTAssertEqual(row.outcomeAbsenceText, "成果未提供，不等于 0 项")
        XCTAssertNil(row.outcomeKnownCount)
        row.outcomes = outcomeRefs([], status: "complete", count: 0)
        XCTAssertEqual(row.outputText, "0 个 PR")
        XCTAssertEqual(row.outcomeAbsenceText, "本期没有已验收成果（已核验）")
        row.outcomes = outcomeRefs(["a", "b"], status: "partial", count: nil)
        XCTAssertEqual(row.outputText, "≥2 项成果")
        XCTAssertNil(row.outcomeAbsenceText)
        row.pullRequests = nil
        XCTAssertEqual(row.outputText, "PR 未提供 · ≥2 项成果")
        row.outcomes = nil
        XCTAssertEqual(row.outputText, "未提供")
        XCTAssertEqual(activityRow("cron").outputText, "—")
        XCTAssertEqual(activityRow("ambiguous").outputText, "—")
        // The expansion of a row without an Outcome record says it is unknown, not that there is none.
        var unknown = activityRow(wi); unknown.pullRequests = CostRowPullRequests(count: 0, item: nil)
        let view = dashboardView(cost(partial: "3", priced: "3", count: 1), events: 1, groups: [unknown])
        let texts = try await renderedTexts(CostRecordDetail(row: unknown, view: view, onClose: {}))
        XCTAssertTrue(texts.contains("成果未提供，不等于 0 项"), texts.joined(separator: " | "))
        XCTAssertFalse(texts.contains { $0.contains("没有成果") || $0.contains("没有已验收成果") })
        var zero = unknown; zero.outcomes = outcomeRefs([], status: "complete", count: 0)
        let zeroTexts = try await renderedTexts(CostRecordDetail(row: zero, view: view, onClose: {}))
        XCTAssertTrue(zeroTexts.contains("本期没有已验收成果（已核验）"), zeroTexts.joined(separator: " | "))
    }

    /// P1-5: the output column filters by the words it shows and sorts by PRs plus outcomes.
    func testOutputColumnFiltersAndSortsByWhatItShows() {
        func row(_ n: Int, prs: Int?, outcomes: Int?) -> CostQueryGroup {
            var row = activityRow("wi_20261019_00\(n)")
            row.pullRequests = prs.map { CostRowPullRequests(count: $0, item: nil) }
            row.outcomes = outcomes.map { outcomeRefs((0..<$0).map { "o\(n)-\($0)" }) }
            return row
        }
        let rows = [row(1, prs: 2, outcomes: 1), row(2, prs: 0, outcomes: 3), row(3, prs: 5, outcomes: 0), row(4, prs: nil, outcomes: nil)]
        XCTAssertEqual(rows.map(\.outputText), ["2 个 PR · 1 项成果", "3 项成果", "5 个 PR", "未提供"])
        func filtered(_ text: String) -> [String] {
            var selection = CostTableSelection(); selection.filters[.outcome] = text
            return selection.rows(rows).compactMap { $0.key["wi"] }.sorted()
        }
        XCTAssertEqual(filtered("1 项成果"), ["wi_20261019_001"])
        XCTAssertEqual(filtered("成果 >=1"), ["wi_20261019_001", "wi_20261019_002"])
        XCTAssertEqual(filtered("2 个 PR"), ["wi_20261019_001"])
        XCTAssertEqual(filtered("PR >=1"), ["wi_20261019_001", "wi_20261019_003"])
        XCTAssertEqual(filtered(">=4"), ["wi_20261019_003"])
        XCTAssertEqual(filtered("3"), ["wi_20261019_001", "wi_20261019_002"])
        XCTAssertEqual(filtered("未提供"), ["wi_20261019_004"])
        XCTAssertEqual(filtered("2 个 PR · 1 项成果"), ["wi_20261019_001"])
        var selection = CostTableSelection(); selection.sortColumn = .outcome
        XCTAssertEqual(selection.rows(rows).map(\.outputSortValue), [5, 3, 3, nil])
        selection.ascending = true
        XCTAssertEqual(selection.rows(rows).map(\.outputSortValue), [3, 3, 5, nil])
    }

    /// P1-6: no commit hash of any length reaches a PR or commit text a person reads.
    @MainActor
    func testNoCommitHashReachesPullRequestOrCommitTexts() async throws {
        let hex = try NSRegularExpression(pattern: Self.hexFragment)
        func hasHash(_ text: String) -> Bool { hex.firstMatch(in: text, range: NSRange(text.startIndex..., in: text)) != nil }
        XCTAssertTrue(hasHash("合并于 10-19 10:00 · 3fa9c2e"), "The pattern catches a short SHA")
        XCTAssertFalse(hasHash("wi_20261019_001 · 10-19 10:00（北京） · $12.00"))
        let sha = "3fa9c2e1b70d4c8e9a1b2c3d4e5f60718293a4b5"
        let pr = WIPullRequest(repository: "bigbird-online/PULSE", number: 1417, mergeCommit: sha,
                               mergedAt: SnapshotDecoder.parseISO8601("2026-10-19T02:00:00Z"), score: 92, reviewedRounds: 1,
                               decision: "review")
        XCTAssertEqual(pr.mergedText, "合并于 10-19 10:00（北京）")
        let commit = PullRequestAnomalies.Commit(repository: "bigbird-online/PULSE", sha: sha,
                                                 committedAt: SnapshotDecoder.parseISO8601("2026-10-19T02:00:00Z"),
                                                 title: "push", author: "x")
        XCTAssertEqual(commit.line, "直接提交 main · PULSE · 10-19 10:00（北京） · push · x")
        var row = activityRow("wi_20261019_001")
        row.pullRequests = CostRowPullRequests(count: 1, item: WIPullRequestWorkItem(wi: "wi_20261019_001", count: 1, costUsd: "3",
            costComplete: true, costPerPullRequestUsd: "3", pullRequests: [pr]))
        let view = dashboardView(cost(partial: "3", priced: "3", count: 1), events: 1, groups: [row])
        var texts = try await renderedTexts(CostRecordDetail(row: row, view: view, onClose: {}))
        XCTAssertTrue(texts.contains("合并于 10-19 10:00（北京）"), texts.joined(separator: " | "))
        let anomalies: [String: Any] = [
            "status": "verified", "reason": NSNull(), "observed_at": "2026-10-19T03:00:00Z",
            "since": "2026-10-12T01:00:00Z", "window_days": 7, "enforced_since": "2026-10-01", "repositories": [],
            "unrecorded_merges": ["count": 0, "items": []], "unenforced_merges": ["count": 0, "items": []],
            "direct_commits": ["count": 1, "items": [["repository": "bigbird-online/PULSE", "sha": sha,
                "committed_at": "2026-10-19T02:00:00Z", "title": "push", "author": "x"]]]]
        let list = try XCTUnwrap(try document { $0["pull_request_anomalies"] = anomalies }.pullRequestAnomalies)
        texts += try await renderedTexts(CostDetailContent.anomalyList(list))
        XCTAssertTrue(texts.contains(commit.line), texts.joined(separator: " | "))
        for text in texts { XCTAssertFalse(hasHash(text), text) }
    }

    /// F9 (walkthrough 12-03): 技术凭据 does not repeat the publication time the window's footer
    /// gives (发布于), and names the price catalog once, as 价格目录.
    @MainActor
    func testTechnicalEvidenceNamesEachTimeOnce() async throws {
        let doc = try document()
        let cost = QueryMachineCost(machineCashUsd: "4", partialMachineCashUsd: nil, cashBasis: "openrouter_standard_token_cash",
                                    reasons: [], unpriced: [])
        let view = dashboardView(cost)
        XCTAssertEqual(CostStatisticsDetail.technicalEvidence(view).map { $0.label }, ["凭据入账", "价格目录"])
        let texts = try await renderedTexts(CostStatisticsDetail(document: doc, view: view, refresh: nil, now: doc.generatedAt))
        XCTAssertFalse(texts.contains("数据发布"), texts.joined(separator: " | "))
        XCTAssertFalse(texts.contains { $0.contains("价表") }, texts.joined(separator: " | "))
    }

    /// P1-7: the statistics detail says why the total is partial or its completeness unproven.
    @MainActor
    func testStatisticsDetailExplainsTheTotalsReasons() async throws {
        let doc = try document()
        let proofGaps = QueryMachineCost(machineCashUsd: nil, partialMachineCashUsd: "4", cashBasis: "openrouter_standard_token_cash",
            reasons: ["source_coverage_unknown", "wi_execution_inventory_unknown"], unpriced: [],
            anomalies: [], proofGaps: ["source_coverage_unknown", "wi_execution_inventory_unknown"])
        var texts = try await renderedTexts(CostStatisticsDetail(document: doc, view: dashboardView(proofGaps), refresh: nil,
                                                                 now: doc.generatedAt))
        XCTAssertTrue(texts.contains("完整性未证明：" + CostText.reason("source_coverage_unknown")), texts.joined(separator: " | "))
        let anomaly = QueryMachineCost(machineCashUsd: nil, partialMachineCashUsd: "4", cashBasis: "openrouter_standard_token_cash",
                                       reasons: ["attribution_unknown"], unpriced: [])
        texts = try await renderedTexts(CostStatisticsDetail(document: doc, view: dashboardView(anomaly), refresh: nil,
                                                             now: doc.generatedAt))
        XCTAssertTrue(texts.contains("需处理：" + CostText.reason("attribution_unknown")), texts.joined(separator: " | "))
    }

    /// P1-8: a WI label's sentence states the attribution state; a cause only with its evidence.
    func testWorkItemLabelsExplainOnlyTheProvenState() throws {
        let cost = QueryMachineCost(machineCashUsd: "1", partialMachineCashUsd: nil,
                                    cashBasis: "openrouter_standard_token_cash", reasons: [], unpriced: [])
        let ambiguous = CostQueryGroup(key: ["wi": "ambiguous"], cost: cost)
        let plain = try XCTUnwrap(ambiguous.workItemMeaning)
        XCTAssertEqual(plain, "现有证据不能确定这部分用量属于哪一个 WI，待核对。")
        XCTAssertFalse(plain.contains("冲突"))
        var held = ambiguous
        held.attribution = CostAttribution(sources: ["holder_supplement": CostAttributionSource(eventCount: 2, pricedMachineCashUsd: "1")])
        XCTAssertEqual(held.workItemMeaning, plain + "其中 2 条用量所在请求期间，会话写过多个 WI。")
        let undeclared = CostQueryGroup(key: ["wi": "undeclared"], cost: cost)
        XCTAssertEqual(undeclared.workItemMeaning, "会话没有声明所属 WI，也不是定时任务；金额照计，需补上声明。")
        // An older publication's 非 WI 工作 (`none`) row reads as 未声明 WI; its `classified`
        // layer keeps the words it was published with.
        var none = CostQueryGroup(key: ["wi": "none"], cost: cost)
        none.attribution = CostAttribution(sources: ["classified": CostAttributionSource(eventCount: 3, pricedMachineCashUsd: "1")])
        XCTAssertEqual(none.workItemMeaning, undeclared.workItemMeaning)
        XCTAssertEqual(none.attribution?.summary(wi: "none"), "确认非 WI 3 条")
        XCTAssertFalse(none.attribution?.summary(wi: "none").contains("已审") ?? true)
        XCTAssertEqual(CostQueryGroup(key: ["wi": "unassigned"], cost: cost).workItemMeaning, "有用量，但现有证据判不出属于哪个 WI。")
    }

    /// F1 (walkthrough 12-03): 归属方式 names each layer by the row it sits on. A named WI's
    /// `classified` usage came from a launch record naming it, never "确认非 WI"; the 非 WI 工作 row's declaration
    /// is a declared none, never a bare "声明" that reads like a WI declaration.
    func testAttributionSummaryWordsFollowTheRow() {
        let sources = CostAttribution(sources: [
            "declared": CostAttributionSource(eventCount: 3542, pricedMachineCashUsd: "1"),
            "holder_supplement": CostAttributionSource(eventCount: 1538, pricedMachineCashUsd: "1"),
            "classified": CostAttributionSource(eventCount: 134, pricedMachineCashUsd: "1")])
        XCTAssertEqual(sources.summary(wi: "wi_20261015_418"), "声明 3542 条 · 按会话写入归入 1538 条 · 按启动记录归入 134 条")
        XCTAssertFalse(sources.summary(wi: "wi_20261015_418").contains("确认非 WI"))
        let declaredNone = CostAttribution(sources: ["declared": CostAttributionSource(eventCount: 68, pricedMachineCashUsd: "1")])
        XCTAssertEqual(declaredNone.summary(wi: "none"), "声明非 WI 68 条")
        // Rows without a named WI keep the plain words.
        for wi in ["none", "cron", "cron:hestia-triage", "undeclared", "unassigned", "ambiguous"] {
            XCTAssertFalse(sources.summary(wi: wi).contains("按启动记录归入"), wi)
        }
        XCTAssertEqual(declaredNone.summary(wi: "wi_20261015_418"), "声明 68 条")
    }

    /// The snapshot keeps v1 source values: the meter's launch records and managed-workspace usage
    /// publish as `classified`, and the row detail's `attribution_sources` keeps them apart. A row
    /// with that field reads 按启动记录归入 / 受管工作区; without it `classified` keeps its words: a
    /// launch record on a named WI's row, confirmed non-WI work on an older `none` row.
    @MainActor
    func testLaunchRecordsAndOlderClassifiedUsageReadApartInTheDetail() async throws {
        func row(_ wi: String, _ exact: String?) throws -> CostQueryGroup {
            let source = #"{"event_count":2,"priced_machine_cash_usd":"2"}"#
            let detail = exact.map { #","detail":{"first_usage_at":null,"last_usage_at":null,"fact_refs":[],"fact_ref_count":2,"#
                + #""attribution_refs":[],"attribution_ref_count":0,"attribution_sources":{"\#($0)":\#(source)}}"# } ?? ""
            let json = #"{"key":{"agent":"aki","wi":"\#(wi)","entrypoint":"feishu","node":"ownermac","runtime":"agy","model":"m"},"#
                + #""cost":{"machine_cash_usd":"2","partial_machine_cash_usd":null,"priced_machine_cash_usd":"2","priced_event_count":2,"#
                + #""cash_basis":"openrouter_standard_token_cash","reasons":[],"unpriced":[]},"#
                + #""usage":{"tokens":{"output":{"known":5,"unknown_event_count":0}},"event_count":2,"known_total_tokens":5},"#
                + #""attribution":{"sources":{"classified":\#(source)}}\#(detail)}"#
            let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
            return try decoder.decode(CostQueryGroup.self, from: Data(json.utf8))
        }
        let expected: [(String, String?, String)] = [
            ("wi_20261112_293", "launch", "归属方式：按启动记录归入 2 条"),
            ("wi_20261112_293", "workspace", "归属方式：受管工作区 2 条"),
            ("wi_20261112_293", nil, "归属方式：按启动记录归入 2 条"),
            ("none", nil, "归属方式：确认非 WI 2 条")]
        for (wi, exact, line) in expected {
            let item = try row(wi, exact)
            XCTAssertEqual("归属方式：" + (item.detailAttributionSummary ?? ""), line, "\(wi) \(exact ?? "-")")
            let texts = try await renderedTexts(CostRecordDetail(row: item, view: dashboardView(item.cost, events: 2, groups: [item]),
                                                                 showsEvidence: true, onClose: {}))
            XCTAssertTrue(texts.contains(line), "\(wi) \(exact ?? "-"): " + texts.joined(separator: "\n"))
        }
    }

    /// F10 (walkthrough 12-03): the footer legend's ● is the same purple as the mark in the WI cells.
    func testTableLegendMarkHasTheCellsColor() throws {
        let hint = CostMarks.tableHint(filtered: false, showsLegend: true)
        XCTAssertEqual(hint.string, "点行展开 · 横向查看更多列 · ● 部分用量按会话写入内核的 WI 归入")
        let dot = (hint.string as NSString).range(of: "●")
        XCTAssertNotEqual(dot.location, NSNotFound)
        XCTAssertEqual(hint.attribute(.foregroundColor, at: dot.location, effectiveRange: nil) as? NSColor, CostMarks.holderSupplement)
        XCTAssertEqual(hint.attribute(.foregroundColor, at: 0, effectiveRange: nil) as? NSColor, NSColor.secondaryLabelColor)
        XCTAssertEqual(CostMarks.tableHint(filtered: true, showsLegend: false).string, "上方合计不随筛选改变")
    }

    /// F7 (walkthrough 12-03): the holder supplement is told once in a row's detail, by the ●
    /// sentence; 归属方式 does not repeat it.
    func testDetailTellsTheHolderSupplementOnce() {
        let cost = QueryMachineCost(machineCashUsd: "1", partialMachineCashUsd: nil,
                                    cashBasis: "openrouter_standard_token_cash", reasons: [], unpriced: [])
        var row = CostQueryGroup(key: ["agent": "hestia", "wi": "wi_20261015_418"], cost: cost)
        row.attribution = CostAttribution(sources: [
            "declared": CostAttributionSource(eventCount: 3542, pricedMachineCashUsd: "1"),
            "holder_supplement": CostAttributionSource(eventCount: 1538, pricedMachineCashUsd: "1")])
        XCTAssertTrue(row.hasHolderSupplement)
        XCTAssertEqual(row.holderSupplementCount, 1538)
        XCTAssertEqual(row.detailAttributionSummary, "声明 3542 条")
        // Only the supplement: no 归属方式 line at all.
        row.attribution = CostAttribution(sources: ["holder_supplement": CostAttributionSource(eventCount: 2, pricedMachineCashUsd: "1")])
        XCTAssertNil(row.detailAttributionSummary)
        row.attribution = nil
        XCTAssertNil(row.detailAttributionSummary)
    }

    /// Round 2 P1-1: a WI without usage whose only Outcome is submitted keeps its row for the
    /// verified merged PR, through the real publisher (the replay case `outcome-submitted-pr`).
    func testRowWithoutUsageStaysForItsMergedPullRequestBesideASubmittedOutcome() throws {
        let doc = try XCTUnwrap(replays()["outcome-submitted-pr"]?.document)
        let view = try XCTUnwrap(doc.activityView(period: .today, at: doc.generatedAt)).naming([])
        let wi = "wi_20260916_778"
        XCTAssertNotNil(view.validOutcomes)
        XCTAssertEqual(view.validOutcomes?.items.filter { $0.wi == wi }.map(\.status), ["submitted"])
        XCTAssertEqual(view.validPullRequests?.summary(for: wi).count, 1)
        XCTAssertFalse((view.pullRequestOnlyGroups ?? []).contains { $0.key["wi"] == wi })
        let rows = CostTableSelection().rows(view.presentationRows)
        let row = try XCTUnwrap(rows.first { $0.key["wi"] == wi }, "The WI's merged PR keeps its row")
        XCTAssertEqual(row.outputCount, 1)
        XCTAssertEqual(row.outputText, "1 个 PR · 成果未提供", "A submitted Outcome is not output and not a proven zero")
        XCTAssertEqual(CostTableColumn.amount.text(row), "—")
        XCTAssertEqual(rows.compactMap(\.outputCount).reduce(0, +), view.validPullRequests?.count)
        // A row with neither output stays out; a broken Outcome extension does not drop the PR.
        var noPR = view; noPR.pullRequestOutputs = nil
        XCTAssertFalse(noPR.presentationRows.contains { $0.key["wi"] == wi })
        var broken = view; broken.outcomes = nil
        XCTAssertEqual(broken.presentationRows.first { $0.key["wi"] == wi }?.outputText, "1 个 PR · 成果未提供")
    }

    /// Round 2 P1-2: only a complete projection makes a count exact; merging keeps the weakest coverage.
    func testObservedOutcomeCountIsALowerBound() {
        var row = activityRow("wi_20261019_001"); row.pullRequests = CostRowPullRequests(count: 0, item: nil)
        row.outcomes = outcomeRefs(["a"], status: "observed", count: 1)
        XCTAssertNil(row.outcomeCount)
        XCTAssertEqual(row.outcomeKnownCount, 1)
        XCTAssertEqual(row.outputText, "≥1 项成果")
        XCTAssertNil(row.outcomeAbsenceText)
        row.outcomes = outcomeRefs(["a"], status: "partial", count: 1)
        XCTAssertEqual(row.outputText, "≥1 项成果")
        row.outcomes = outcomeRefs(["a"])
        XCTAssertEqual(row.outputText, "1 项成果")
        let merged = CostQueryGroup.mergedOutcomes([outcomeRefs(["a"]), outcomeRefs(["a", "b"], status: "observed", count: 2)])
        XCTAssertEqual(merged?.status, "observed")
        XCTAssertNil(merged?.exactCount)
        XCTAssertEqual(merged?.knownCount, 2)
        let complete = CostQueryGroup.mergedOutcomes([outcomeRefs(["a"]), outcomeRefs(["a", "b"])])
        XCTAssertEqual(complete?.exactCount, 2)
        // Filters: a lower bound meets only ">=" and ">" conditions it already satisfies.
        row.outcomes = outcomeRefs(["a"], status: "observed", count: 1)
        let selection = CostTableSelection()
        XCTAssertFalse(selection.outputMatches(row, text: "1 项成果"))
        XCTAssertFalse(selection.outputMatches(row, text: "成果 <=1"))
        XCTAssertTrue(selection.outputMatches(row, text: "成果 >=1"))
        XCTAssertFalse(selection.outputMatches(row, text: "成果 >1"))
        XCTAssertFalse(selection.outputMatches(row, text: "1"))
        XCTAssertTrue(selection.outputMatches(row, text: ">=1"))
        XCTAssertTrue(selection.outputMatches(row, text: "0 个 PR"))
    }

    /// Round 3 P1-1: each WI without usage carries its own Outcome coverage. In the
    /// `outcome-mixed-coverage` replay only wi_20260916_721 has complete quality coverage.
    func testOutcomeOnlyRowsUseTheirOwnWorkItemCoverage() throws {
        let doc = try XCTUnwrap(replays()["outcome-mixed-coverage"]?.document)
        for period in CostPeriod.allCases {
            let view = try XCTUnwrap(doc.activityView(period: period, at: doc.generatedAt)).naming([])
            XCTAssertNotEqual(view.validOutcomes?.status, "complete", "The view as a whole is not covered")
            let rows = CostTableSelection().rows(view.presentationRows)
            let covered = try XCTUnwrap(rows.first { $0.key["wi"] == "wi_20260916_721" })
            let uncovered = try XCTUnwrap(rows.first { $0.key["wi"] == "wi_20260916_722" })
            XCTAssertEqual(covered.outcomes?.status, "complete")
            XCTAssertEqual(covered.outcomeCount, 1)
            XCTAssertEqual(covered.outputText, "1 项成果")
            XCTAssertNil(uncovered.outcomeCount)
            XCTAssertEqual(uncovered.outcomeKnownCount, 1)
            XCTAssertEqual(uncovered.outputText, "≥1 项成果")
            var selection = CostTableSelection(); selection.filters[.outcome] = "1 项成果"
            XCTAssertEqual(selection.rows(view.presentationRows).map { $0.key["wi"] }, ["wi_20260916_721"])
            selection.filters[.outcome] = "成果 >=1"
            XCTAssertEqual(Set(selection.rows(view.presentationRows).compactMap { $0.key["wi"] }),
                           ["wi_20260916_721", "wi_20260916_722"])
        }
    }

    /// Round 3 P1-2: exact counts and lower bounds read one normalized number condition.
    func testLowerBoundFilterReadsThousandsSeparatorsLikeExactCounts() {
        var row = activityRow("wi_20261019_001"); row.pullRequests = CostRowPullRequests(count: 0, item: nil)
        let refs = (0..<1000).map { "o-\($0)" }
        let selection = CostTableSelection()
        for status in ["complete", "observed", "partial"] {
            row.outcomes = outcomeRefs(refs, status: status, count: status == "partial" ? nil : 1000)
            for text in ["成果 >=1,000", "成果 >= 1,000", "成果 >=1000", "成果 >999", ">=1,000", "成果 >= $1,000"] {
                XCTAssertTrue(selection.outputMatches(row, text: text), "\(status) \(text)")
            }
            XCTAssertFalse(selection.outputMatches(row, text: "成果 >1,000"), status)
            XCTAssertEqual(selection.outputMatches(row, text: "1,000 项成果"), status == "complete", status)
            XCTAssertEqual(selection.outputMatches(row, text: "成果 <=1,000"), status == "complete", status)
        }
        XCTAssertEqual(CostTableSelection.numericCondition(" >= 1,000 "), .compare(">=", 1000))
        XCTAssertEqual(CostTableSelection.numericCondition("1,000..2,000"), .range(1000, 2000))
        XCTAssertEqual(CostTableSelection.numericCondition("$1,000"), .equal(1000))
        XCTAssertNil(CostTableSelection.numericCondition("未提供"))
        // The amount column reads the same conditions.
        var amount = CostTableSelection(); amount.filters[.amount] = ">= $1,000"
        XCTAssertTrue(amount.rows([part("hestia", "wi_20261019_001", entry: "telegram", model: "m", amount: "1200")]).count == 1)
    }
}

/// The card's one line per Agent: outputs and amounts added up from the full table's rows.
extension CostDashboardTests {
    private func agentFixture() -> [CostQueryGroup] {
        let shared = "wi_20261204_001", small = "wi_20261204_002", unknownPRs = "wi_20261204_003",
            knownPRs = "wi_20261204_004", outputsOnly = "wi_20261204_005"
        func with(_ row: CostQueryGroup, prs: Int?, outcomes: WIOutcomeReferences? = nil) -> CostQueryGroup {
            var copy = row
            copy.pullRequests = CostRowPullRequests(count: prs, item: nil)
            copy.outcomes = outcomes
            return copy
        }
        return [
            // Hestia: two WIs, the larger share of a WI Pulse also worked on, a scheduled job and undeclared usage.
            with(part("hestia", shared, entry: "telegram", model: "claude-opus-5-5", amount: "7"), prs: 3,
                 outcomes: outcomeRefs(["o-1"])),
            with(part("hestia", shared, entry: "codex_app", model: "gpt-6.2-sol", amount: "3"), prs: 3,
                 outcomes: outcomeRefs(["o-1"])),
            with(part("hestia", small, entry: "telegram", model: "claude-opus-5-5", amount: "5"), prs: 2,
                 outcomes: outcomeRefs([], status: "complete", count: 0)),
            part("hestia", "cron:daily-digest", entry: "automation", model: "claude-opus-5-5", amount: "1"),
            part("hestia", "undeclared", entry: "telegram", model: "claude-opus-5-5", amount: "2"),
            // Pulse: the smaller share of the shared WI, a WI whose PRs are unknown and an incomplete amount.
            with(part("pulse", shared, entry: "telegram", model: "claude-opus-5-5", amount: "1"), prs: 3,
                 outcomes: outcomeRefs(["o-1"])),
            with(part("pulse", unknownPRs, entry: "telegram", model: "claude-opus-5-5", amount: "4",
                      reasons: ["missing_or_invalid_price"]), prs: nil,
                 outcomes: outcomeRefs(["o-2", "o-3"], status: "partial", count: nil)),
            with(part("pulse", knownPRs, entry: "feishu", model: "claude-opus-5-5", amount: "3"), prs: 2),
            // Duke: usage without a price.
            part("duke", "undeclared", entry: "telegram", model: "m", amount: nil, reasons: ["missing_or_invalid_price"]),
            // Emi: outputs only, no usage this period.
            with(part("emi", outputsOnly, entry: "not_applicable", model: "not_applicable", amount: nil, events: 0,
                      reasons: ["no_usage_observations"]), prs: 1),
        ]
    }

    func testAgentSummaryAddsUpEachAgentsRowsAndCountsSharedOutputOnce() throws {
        let parts = agentFixture()
        let rows = CostTableSelection().rows(parts)
        let agents = CostAgentSummary.summaries(rows)
        // Every Agent, highest amount first; unpriced after known amounts; outputs only last.
        XCTAssertEqual(agents.map(\.name), ["Hestia", "Pulse", "Duke", "Emi"])
        XCTAssertEqual(agents.map(\.amountText), ["$18.00", "$8.00", "未计价", "—"])
        XCTAssertEqual(agents.map(\.outputText),
                       ["5 个 PR · 1 项成果", "≥2 个 PR · ≥2 项成果", "—", "1 个 PR · 成果未提供"])
        // The amounts add up to the full table: scheduled jobs and undeclared usage included.
        XCTAssertEqual(agents.compactMap(\.total.cost.amount).reduce(0, +), rows.compactMap(\.cost.amount).reduce(0, +))
        XCTAssertEqual(agents.compactMap(\.total.cost.amount).reduce(0, +), parts.compactMap(\.cost.amount).reduce(0, +))
        let hestia = agents[0], pulse = agents[1], duke = agents[2], emi = agents[3]
        XCTAssertEqual(hestia.rows.count, 4, "Two WIs, the scheduled job and the undeclared row")
        XCTAssertFalse(hestia.amountNeedsAttention)
        // The shared WI's 3 PRs and its outcome count once, on Hestia, the larger share.
        XCTAssertEqual(rows.compactMap(\.outputCount).reduce(0, +), 3 + 2 + 2 + 1)
        // An incomplete amount reads like the 金额 cell: orange, the priced part only.
        XCTAssertTrue(pulse.amountNeedsAttention)
        XCTAssertEqual(pulse.total.cost.partialText, "金额为已计价部分，完整成本未知")
        XCTAssertTrue(duke.amountNeedsAttention)
        XCTAssertFalse(emi.amountNeedsAttention, "No usage is not an anomaly")
    }

    func testAgentSummaryKeepsTheRowWordingAndTheWeakestCoverage() {
        // One row: the Agent's line reads exactly like its 产出 cell.
        let variants: [(Int?, WIOutcomeReferences?)] = [
            (0, nil), (2, nil), (nil, nil), (0, outcomeRefs([], status: "complete", count: 0)),
            (1, outcomeRefs(["a"])), (nil, outcomeRefs(["a", "b"], status: "partial", count: nil)),
            (0, outcomeRefs([], status: "unavailable", count: nil)),
        ]
        for (prs, outcomes) in variants {
            var row = activityRow("wi_20261204_010")
            row.pullRequests = prs.map { CostRowPullRequests(count: $0, item: nil) }
            row.outcomes = outcomes
            let rows = CostTableSelection().rows([row])
            XCTAssertEqual(CostAgentSummary.summaries(rows).first?.outputText, rows.first?.outputText)
        }
        // Two rows: an exact count stays exact only when both are; nothing known is "未提供".
        func agent(_ a: (Int?, WIOutcomeReferences?), _ b: (Int?, WIOutcomeReferences?)) -> String? {
            let rows = [a, b].enumerated().map { index, value -> CostQueryGroup in
                var row = activityRow("wi_20261204_02\(index)")
                row.pullRequests = value.0.map { CostRowPullRequests(count: $0, item: nil) }
                row.outcomes = value.1
                return row
            }
            return CostAgentSummary.summaries(CostTableSelection().rows(rows)).first?.outputText
        }
        XCTAssertEqual(agent((1, outcomeRefs(["a"])), (2, outcomeRefs(["b", "c"]))), "3 个 PR · 3 项成果")
        XCTAssertEqual(agent((1, outcomeRefs(["a"])), (2, outcomeRefs(["b"], status: "observed"))), "3 个 PR · ≥2 项成果")
        XCTAssertEqual(agent((1, outcomeRefs(["a"])), (nil, nil)), "≥1 个 PR · ≥1 项成果")
        XCTAssertEqual(agent((0, nil), (nil, nil)), "未提供", "Nothing known beyond a zero")
        XCTAssertEqual(agent((nil, nil), (nil, nil)), "未提供")
        XCTAssertEqual(agent((0, outcomeRefs([], status: "complete", count: 0)), (0, outcomeRefs([], status: "complete", count: 0))),
                       "0 个 PR")
        // Only non-WI rows: no output to count.
        let cron = CostTableSelection().rows([activityRow("cron"), activityRow("undeclared")])
        XCTAssertEqual(CostAgentSummary.summaries(cron).map(\.outputText), ["—"])
    }

    /// The card follows the dashboard's period; a line opens the unchanged full window filtered to its Agent.
    @MainActor
    func testAgentCardFollowsThePeriodAndOpensTheFullWindowFiltered() async throws {
        NSApp.accessibilitySetValue(true, forAttribute: NSAccessibility.Attribute(rawValue: "AXEnhancedUserInterface"))
        let replay = try XCTUnwrap(replays()["activity-many"])
        let doc = replay.document
        let transport = CostCountingTransport(payload: replay.payload)
        let store = SnapshotStore(transport: transport, cache: MemorySnapshotCache(), now: { doc.generatedAt })
        await store.refresh()
        let browser = CostBrowserState(period: .week)
        let host = NSHostingView(rootView: CostDashboardView(document: doc, now: doc.generatedAt, tablePreferences: nil,
            browser: browser, onOpenDetails: { browser.openDetails(store: store, preferences: nil) }).frame(width: 392))
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 392, height: 1400), styleMask: [.titled],
                              backing: .buffered, defer: false)
        window.contentView = host; window.orderFront(nil)
        defer { window.orderOut(nil); browser.window?.close() }
        func ids(_ v: NSView) -> [String] { [v.identifier?.rawValue].compactMap { $0 } + v.subviews.flatMap(ids) }
        var lines: [CostPeriod: [String]] = [:]
        for period in [CostPeriod.week, .today, .month] {
            browser.period = period
            try await Task.sleep(nanoseconds: 150_000_000); host.layoutSubtreeIfNeeded()
            let rows = try XCTUnwrap(doc.activityView(period: period, at: doc.generatedAt)).presentationRows
            let agents = CostAgentSummary.summaries(CostTableSelection().rows(rows))
            XCTAssertEqual(ids(host).filter { $0.hasPrefix("cost-agent-row-") }, agents.map { "cost-agent-row-" + $0.id },
                           "\(period): one line per Agent, in amount order")
            let texts = visibleTexts(host)
            for agent in agents {
                let tenant = CostTableColumn.available(in: rows).contains(.tenant) ? (agent.tenantText ?? "") + " · " : ""
                XCTAssertTrue(texts.contains(tenant + agent.name + "：" + agent.outputText + "，" + agent.amountText + agent.completenessSuffix), "\(period) \(agent.name)")
            }
            XCTAssertTrue(texts.contains { $0.hasPrefix("查看全部 \(CostTableSelection().rows(rows).count) 行") }, "\(period)")
            lines[period] = agents.map { $0.name + $0.amountText }
        }
        XCTAssertNotEqual(lines[.today], lines[.month], "The periods are not shown side by side; each has its own figures")
        // A line opens the full window filtered to that Agent; the window keeps its eight columns.
        browser.period = .week
        let rows = try XCTUnwrap(doc.activityView(period: .week, at: doc.generatedAt)).presentationRows
        for agent in CostAgentSummary.summaries(CostTableSelection().rows(rows)) {
            browser.filter(to: agent)
            XCTAssertEqual(Set(browser.selection.rows(rows).map(\.id)), Set(agent.rows.map(\.id)), agent.name)
        }
        let first = try XCTUnwrap(CostAgentSummary.summaries(CostTableSelection().rows(rows)).first)
        browser.filter(to: first)
        browser.openDetails(store: store, preferences: nil)
        let full = try XCTUnwrap(browser.window?.contentView)
        try await Task.sleep(nanoseconds: 150_000_000); full.layoutSubtreeIfNeeded()
        func grid(_ v: NSView) -> CostGridContainer? { (v as? CostGridContainer) ?? v.subviews.compactMap(grid).first }
        let table = try XCTUnwrap(grid(full))
        XCTAssertEqual(table.table.numberOfColumns, 9)
        XCTAssertEqual(table.table.numberOfRows, first.rows.count)
        XCTAssertFalse(table.clear.isHidden, "The card line's filter can be cleared in the window")
        let fetches = await transport.calls
        XCTAssertEqual(fetches, 1, "Opening from the card never fetches")
    }
}

extension CostDashboardTests {
    private func agents(_ amounts: [String?]) -> [CostQueryGroup] {
        amounts.enumerated().map { index, amount in
            part("agent\(index)", "wi_20261204_1\(index)", entry: "telegram", model: "m", amount: amount,
                 reasons: amount == nil ? ["missing_or_invalid_price"] : [])
        }
    }

    @MainActor
    private func previewHost(_ rows: [CostQueryGroup], _ browser: CostBrowserState) async throws -> NSHostingView<AnyView> {
        NSApp.accessibilitySetValue(true, forAttribute: NSAccessibility.Attribute(rawValue: "AXEnhancedUserInterface"))
        let host = NSHostingView(rootView: AnyView(CostCompactPreview(rows: rows, browser: browser, onOpenDetails: {}).frame(width: 392)))
        host.frame = NSRect(x: 0, y: 0, width: 392, height: 900)
        try await Task.sleep(nanoseconds: 150_000_000); host.layoutSubtreeIfNeeded()
        return host
    }

    private func anchorIDs(_ v: NSView) -> [String] { [v.identifier?.rawValue].compactMap { $0 } + v.subviews.flatMap(anchorIDs) }

    @MainActor
    func testAgentCardShowsAllAgentsInDescendingCostOrder() async throws {
        let rows = agents(["30", "60", "50", "40", "70", "2", nil])
        let host = try await previewHost(rows, CostBrowserState())
        let shown = anchorIDs(host).filter { $0.hasPrefix("cost-agent-row-") }
        XCTAssertEqual(shown, [4, 1, 2, 3, 0, 5, 6].map { "cost-agent-row-owner/agent\($0)" })
        XCTAssertTrue(visibleTexts(host).contains { $0.hasPrefix("查看全部 7 行") })
    }

    @MainActor
    func testAgentCardShowsAllAgentsWithSparseOrEmptyData() async throws {
        for amounts in [["5", "4", "3", "2", "1"], ["3", nil], [String?]()] {
            let rows = agents(amounts)
            let host = try await previewHost(rows, CostBrowserState())
            XCTAssertEqual(anchorIDs(host).filter { $0.hasPrefix("cost-agent-row-") }.count, amounts.count)
            XCTAssertFalse(anchorIDs(host).contains("cost-agent-rest"), "\(amounts.count) Agents")
            XCTAssertFalse(visibleTexts(host).contains { $0.hasPrefix("其余") })
        }
    }
}

extension CostDashboardTests {
    func testAgentCardCreditsSharedWorkItemByCrossTenantAmount() {
        let wi = "wi_20261204_201"
        func row(_ tenant: String, _ agent: String, _ amount: String) -> CostQueryGroup {
            let base = part(agent, wi, entry: "telegram", model: "m", amount: amount)
            var key = base.key
            key["tenant"] = tenant
            var row = CostQueryGroup(key: key, cost: base.cost, usage: base.usage)
            row.pullRequests = CostRowPullRequests(count: 2, item: nil)
            row.outcomes = WIOutcomeReferences(status: "complete", count: 1, knownCount: 1,
                                               refs: ["ccf1_" + String(repeating: "a", count: 64)],
                                               metricScope: "wi_reference_not_runtime_allocation")
            return row
        }
        let source = [row("owner", "hestia", "6"), row("team-b", "hestia", "6"),
                      row("owner", "pulse", "10")]
        let lines = CostAgentSummary.summaries(CostQueryGroup.workItemRows(source))
        XCTAssertEqual(lines.map(\.agent), ["hestia", "pulse"])
        XCTAssertEqual(lines.map(\.amountText), ["$12.00", "$10.00"])
        XCTAssertEqual(lines.map(\.outputText), ["2 个 PR · 1 项成果", "—"])
    }

    /// An Agent active under two tenants gets one total and a shared WI counts once.
    @MainActor
    func testAgentCardCombinesAnAgentAcrossTenants() async throws {
        let wi = "wi_20261204_201"
        func under(_ tenant: String, _ row: CostQueryGroup, prs: Int?) -> CostQueryGroup {
            var key = row.key; key["tenant"] = tenant
            var copy = CostQueryGroup(key: key, cost: row.cost, usage: row.usage)
            copy.pullRequests = CostRowPullRequests(count: prs, item: nil)
            copy.tenant = CostTenantIdentity(id: tenant, name: tenant == "team-b" ? "Declared team B" : "owner",
                                             bindingRefs: ["ccf1_" + String(repeating: tenant == "team-b" ? "b" : "a", count: 64)])
            return copy
        }
        let rows = [under("owner", part("hestia", wi, entry: "telegram", model: "m", amount: "9"), prs: 4),
                    under("team-b", part("hestia", wi, entry: "telegram", model: "m", amount: "3"), prs: 4),
                    under("team-b", part("pulse", "wi_20261204_202", entry: "feishu", model: "m", amount: "5"), prs: 1)]
        let merged = CostTableSelection().rows(rows)
        let lines = CostAgentSummary.summaries(merged)
        XCTAssertEqual(lines.map(\.id), ["hestia", "team-b/pulse"])
        XCTAssertEqual(lines.map(\.tenantText), ["Declared team B、owner", "Declared team B"])
        // The shared WI's 4 PRs count once, on the larger line.
        XCTAssertEqual(lines.map(\.outputText), ["4 个 PR · 成果未提供", "1 个 PR · 成果未提供"])
        XCTAssertEqual(lines.map(\.amountText), ["$12.00", "$5.00"])
        // A line filters the full table by its Agent and tenant: exactly its rows.
        let browser = CostBrowserState()
        for line in lines {
            browser.filter(to: line)
            XCTAssertEqual(browser.selection.exact?.keys, line.tenant.map { ["agent": line.agent, "tenant": $0] } ?? ["agent": line.agent])
            XCTAssertTrue(browser.selection.filters.isEmpty)
            XCTAssertEqual(Set(browser.selection.rows(rows).map(\.id)), Set(line.rows.map(\.id)), line.id)
        }
        // The card's header and lines carry the tenant.
        let host = try await previewHost(rows, CostBrowserState())
        XCTAssertEqual(anchorIDs(host).filter { $0.hasPrefix("cost-agent-row-") }, lines.map { "cost-agent-row-" + $0.id })
        let texts = visibleTexts(host)
        XCTAssertTrue(texts.contains("租户"), texts.joined(separator: " | "))
        XCTAssertTrue(texts.contains("Declared team B、owner · Hestia：4 个 PR · 成果未提供，$12.00"), texts.joined(separator: " | "))
    }
}

extension CostDashboardTests {
    /// A card line filters the full window by its published tenant and agent values exactly:
    /// one display name shared by two tenants, or one name inside another, adds no rows.
    /// Typed filters keep matching the text a cell contains.
    @MainActor
    func testCardLineFiltersByExactTenantAndAgent() {
        func row(_ tenant: String, _ name: String, _ agent: String, _ amount: String) -> CostQueryGroup {
            let base = part(agent, "wi_20261204_30\(amount)", entry: "telegram", model: "m", amount: amount)
            var key = base.key; key["tenant"] = tenant
            var copy = CostQueryGroup(key: key, cost: base.cost, usage: base.usage)
            copy.tenant = CostTenantIdentity(id: tenant, name: name, bindingRefs: ["ccf1_" + String(repeating: "c", count: 64)])
            return copy
        }
        let rows = [row("team", "Team", "pulse", "9"), row("team-b", "Team B", "pulse", "8"),
                    row("team", "Team", "pulse-ops", "7"), row("team2", "Team", "pulse", "6")]
        let lines = CostAgentSummary.summaries(CostTableSelection().rows(rows))
        XCTAssertEqual(lines.map(\.id), ["pulse", "team/pulse-ops"])
        let browser = CostBrowserState()
        for line in lines {
            browser.filter(to: line)
            let shown = browser.selection.rows(rows)
            XCTAssertEqual(shown.count, line.rows.count, line.id)
            XCTAssertEqual(Set(shown.map(\.id)), Set(line.rows.map(\.id)), line.id)
            XCTAssertTrue(browser.selection.isFiltered)
        }
        browser.filter(to: lines[0])
        XCTAssertEqual(browser.selection.filterText, "Agent Pulse")
        // Clearing drops the card line with the typed filters; a changed period does too.
        browser.selection.clearFilters()
        XCTAssertNil(browser.selection.exact)
        XCTAssertEqual(browser.selection.rows(rows).count, 4)
        browser.filter(to: lines[0]); browser.period = .week
        XCTAssertNil(browser.selection.exact)
        // A typed filter still matches what a cell contains.
        var typed = CostTableSelection(); typed.filters[.agent] = "pulse"
        XCTAssertEqual(typed.rows(rows).count, 4)
        typed.filters[.tenant] = "Team"
        XCTAssertEqual(typed.rows(rows).count, 4)
    }
}

extension CostDashboardTests {
    /// Seven Agents with known outputs: 产出 is PRs plus accepted outcomes, compared as numbers.
    private func sortFixture() -> [CostQueryGroup] {
        let outputs: [(Int?, WIOutcomeReferences?)] = [
            (1, outcomeRefs((1...9).map { "o\($0)" })), (3, nil), (nil, nil),
            (0, outcomeRefs([], status: "complete", count: 0)), (12, nil), (5, nil), (1, nil),
        ]
        return zip(agents(["70", "60", "50", "40", "30", "2", nil]), outputs).map { row, output in
            var copy = row
            copy.pullRequests = output.0.map { CostRowPullRequests(count: $0, item: nil) }
            copy.outcomes = output.1
            return copy
        }
    }

    /// Presses the control whose spoken label passes `matches`, as VoiceOver would.
    @MainActor
    private func pressControl(_ host: NSView, _ name: String, matches: @escaping (String) -> Bool) async throws {
        var target: NSObject?
        func find(_ object: AnyObject, _ depth: Int) {
            guard target == nil, depth < 60, let element = object as? NSObject else { return }
            if element.responds(to: NSSelectorFromString("accessibilityLabel")),
               (element.value(forKey: "accessibilityLabel") as? String).map(matches) == true,
               element.responds(to: NSSelectorFromString("accessibilityPerformPress")) { target = element; return }
            if element.responds(to: NSSelectorFromString("accessibilityChildren")) {
                for child in (element.value(forKey: "accessibilityChildren") as? [Any]) ?? [] { find(child as AnyObject, depth + 1) }
            }
            (element as? NSView)?.subviews.forEach { find($0, depth + 1) }
        }
        find(host, 0)
        let control = try XCTUnwrap(target, "A pressable control: \(name)")
        _ = control.perform(NSSelectorFromString("accessibilityPerformPress"))
        try await Task.sleep(nanoseconds: 150_000_000); host.layoutSubtreeIfNeeded()
    }

    /// The card's lines sort by any of its columns like the full table's rows: 金额 and 产出 by number
    /// with unknowns last either way, text by what is shown; a header click flips or starts the direction.
    func testCardLinesSortByEachColumn() {
        let lines = CostAgentSummary.summaries(CostTableSelection().rows(sortFixture()))
        func ids(_ column: CostTableColumn, _ ascending: Bool) -> [String] {
            CostAgentSummary.sorted(lines, by: column, ascending: ascending).map(\.agent)
        }
        XCTAssertEqual(lines.map(\.agent), ["agent0", "agent1", "agent2", "agent3", "agent4", "agent5", "agent6"],
                       "Default: 金额 descending, unpriced last")
        XCTAssertEqual(ids(.amount, false), lines.map(\.agent))
        XCTAssertEqual(ids(.amount, true), ["agent5", "agent4", "agent3", "agent2", "agent1", "agent0", "agent6"])
        // 产出 by PRs plus outcomes: "1 个 PR · 9 项成果" (10) ranks above "3 个 PR"; a verified 0 is a number.
        XCTAssertEqual(lines.map(\.outputSortValue), [10, 3, nil, 0, 12, 5, 1])
        XCTAssertEqual(ids(.outcome, false), ["agent4", "agent0", "agent5", "agent1", "agent6", "agent3", "agent2"])
        XCTAssertEqual(ids(.outcome, true), ["agent3", "agent6", "agent1", "agent5", "agent0", "agent4", "agent2"])
        XCTAssertEqual(ids(.agent, true), lines.map(\.agent).sorted())
        XCTAssertEqual(ids(.agent, false), Array(lines.map(\.agent).sorted().reversed()))
        // A line with output but no usage stays after the unpriced one in either direction.
        var idleRow = part("idle", "wi_20261204_400", entry: "telegram", model: "m", amount: "0", events: 0)
        idleRow.pullRequests = CostRowPullRequests(count: 1, item: nil)
        let idle = CostAgentSummary.summaries(CostTableSelection().rows([idleRow] + sortFixture()))
        XCTAssertEqual(idle.count, 8)
        XCTAssertEqual(CostAgentSummary.sorted(idle, by: .amount, ascending: true).suffix(2).map(\.agent), ["agent6", "idle"])
        XCTAssertEqual(CostAgentSummary.sorted(idle, by: .amount, ascending: false).suffix(2).map(\.agent), ["agent6", "idle"])
        // A click on another header starts descending for numbers, ascending for text; again flips it.
        var selection = CostTableSelection()
        XCTAssertEqual([selection.sortColumn: selection.ascending], [.amount: false])
        selection.sort(by: .amount); XCTAssertEqual([selection.sortColumn: selection.ascending], [.amount: true])
        selection.sort(by: .outcome); XCTAssertEqual([selection.sortColumn: selection.ascending], [.outcome: false])
        selection.sort(by: .outcome); XCTAssertEqual([selection.sortColumn: selection.ascending], [.outcome: true])
        selection.sort(by: .agent); XCTAssertEqual([selection.sortColumn: selection.ascending], [.agent: true])
        selection.sort(by: .tenant); XCTAssertEqual([selection.sortColumn: selection.ascending], [.tenant: true])
    }

    /// Clicking the card headers sorts all Agent rows and shares the sort with the full window.
    @MainActor
    func testCardHeaderClickSortsAllLines() async throws {
        let rows = sortFixture()
        let lines = CostAgentSummary.summaries(CostTableSelection().rows(rows))
        let browser = CostBrowserState()
        let host = try await previewHost(rows, browser)
        func shown() -> [String] { anchorIDs(host).filter { $0.hasPrefix("cost-agent-row-") } }
        /// A header reads its title, with " ↑" or " ↓" when it is the sorted column.
        func header(_ title: String) async throws {
            try await pressControl(host, title) { $0 == title || $0 == title + " ↑" || $0 == title + " ↓" }
        }
        func expect(_ column: CostTableColumn, _ ascending: Bool, _ marker: String, line: UInt = #line) {
            let order = CostAgentSummary.sorted(lines, by: column, ascending: ascending)
            XCTAssertEqual(shown(), order.map { "cost-agent-row-" + $0.id }, line: line)
            let texts = visibleTexts(host)
            XCTAssertTrue(texts.contains(marker), texts.joined(separator: " | "), line: line)
            XCTAssertEqual(browser.selection.sortColumn, column, line: line)
            XCTAssertEqual(browser.selection.ascending, ascending, line: line)
        }
        expect(.amount, false, "金额 ↓")
        XCTAssertTrue(visibleTexts(host).contains("产出"), "Only the sorted column carries a marker")
        try await header("金额")
        expect(.amount, true, "金额 ↑")
        try await header("产出")
        expect(.outcome, false, "产出 ↓")
        try await header("产出")
        expect(.outcome, true, "产出 ↑")
        try await header("Agent")
        expect(.agent, true, "Agent ↑")
        // The full window reads the same sort.
        XCTAssertEqual(browser.selection.rows(rows).map { $0.key["agent"] }, lines.map(\.agent).sorted())
        // A full-window sort on a column the card lacks shows here as 金额 ↓; a click on 金额 flips it.
        browser.selection.sortColumn = .wi; browser.selection.ascending = true
        try await Task.sleep(nanoseconds: 150_000_000); host.layoutSubtreeIfNeeded()
        XCTAssertEqual(shown(), lines.map { "cost-agent-row-" + $0.id })
        XCTAssertTrue(visibleTexts(host).contains("金额 ↓"))
        try await header("金额")
        expect(.amount, true, "金额 ↑")
        // A line still opens the full window filtered to its tenant and Agent.
        let first = CostAgentSummary.sorted(lines, by: .amount, ascending: true)[0]
        try await pressControl(host, first.name) { $0.contains(first.name + "：") }
        XCTAssertEqual(browser.selection.exact?.keys["agent"], first.agent)
        XCTAssertEqual(browser.selection.sortColumn, .amount, "Opening a line keeps the sort")
    }
}

extension CostDashboardTests {
    /// An Agent whose WIs read "0 个 PR" verified on one and nothing known on the other shows
    /// "未提供", and sorts as unknown: after every known output in both directions, never as 0.
    /// A verified zero alone still sorts as 0.
    func testCardOutputSortKeyFollowsTheCellAcrossWorkItems() {
        func row(_ agent: String, _ wi: String, prs: Int?, outcomes: WIOutcomeReferences?, amount: String) -> CostQueryGroup {
            var copy = part(agent, wi, entry: "telegram", model: "m", amount: amount)
            copy.pullRequests = prs.map { CostRowPullRequests(count: $0, item: nil) }
            copy.outcomes = outcomes
            return copy
        }
        let zero = outcomeRefs([], status: "complete", count: 0)
        let rows = [row("mixed", "wi_20261204_501", prs: 0, outcomes: zero, amount: "9"),
                    row("mixed", "wi_20261204_502", prs: nil, outcomes: nil, amount: "8"),
                    row("one", "wi_20261204_503", prs: 1, outcomes: nil, amount: "7"),
                    row("zero", "wi_20261204_504", prs: 0, outcomes: zero, amount: "6")]
        let lines = CostAgentSummary.summaries(CostTableSelection().rows(rows))
        let byAgent = Dictionary(uniqueKeysWithValues: lines.map { ($0.agent, $0) })
        XCTAssertEqual(byAgent["mixed"]?.outputText, "未提供")
        XCTAssertNil(byAgent["mixed"]?.outputSortValue, "未提供 is unknown, not 0")
        XCTAssertEqual(byAgent["zero"]?.outputText, "0 个 PR")
        XCTAssertEqual(byAgent["zero"]?.outputSortValue, 0)
        XCTAssertEqual(byAgent["one"]?.outputSortValue, 1)
        func order(_ ascending: Bool) -> [String] {
            CostAgentSummary.summaries(CostTableSelection().rows(rows), by: .outcome, ascending: ascending).map(\.agent)
        }
        XCTAssertEqual(order(true), ["zero", "one", "mixed"])
        XCTAssertEqual(order(false), ["one", "zero", "mixed"])
        // Every line: the key is nil exactly when the cell has nothing known.
        for line in lines { XCTAssertEqual(line.outputSortValue == nil, ["—", "未提供"].contains(line.outputText), line.agent) }
    }

    /// The 租户 header sorts by the tenant name shown, not the published value, both ways; the
    /// full window reads the same sort.
    @MainActor
    func testCardTenantHeaderSortsByTheShownNameAndSharesTheSort() async throws {
        func row(_ tenant: String, _ name: String, _ agent: String, _ amount: String) -> CostQueryGroup {
            let base = part(agent, "wi_20261204_6\(amount)", entry: "telegram", model: "m", amount: amount)
            var key = base.key; key["tenant"] = tenant
            var copy = CostQueryGroup(key: key, cost: base.cost, usage: base.usage)
            copy.tenant = CostTenantIdentity(id: tenant, name: name, bindingRefs: ["ccf1_" + String(repeating: "d", count: 64)])
            return copy
        }
        // Raw values a < m < z; shown names Zeta > Mid > Alpha.
        let rows = [row("a-team", "Zeta", "pulse", "9"), row("z-team", "Alpha", "hestia", "8"),
                    row("m-team", "Mid", "duke", "7"), row("a-team", "Zeta", "emi", "6")]
        let browser = CostBrowserState()
        let host = try await previewHost(rows, browser)
        func shownTenants() -> [String] {
            anchorIDs(host).filter { $0.hasPrefix("cost-agent-row-") }.map { String($0.dropFirst("cost-agent-row-".count).prefix { $0 != "/" }) }
        }
        func detailTenants() -> [String] { browser.selection.rows(rows).compactMap { $0.key["tenant"] } }
        func press(_ title: String) async throws {
            try await pressControl(host, title) { $0 == title || $0 == title + " ↑" || $0 == title + " ↓" }
        }
        try await press("租户")
        XCTAssertEqual([browser.selection.sortColumn: browser.selection.ascending], [.tenant: true])
        XCTAssertTrue(visibleTexts(host).contains("租户 ↑"), visibleTexts(host).joined(separator: " | "))
        XCTAssertEqual(shownTenants(), ["z-team", "m-team", "a-team", "a-team"], "Alpha, Mid, Zeta")
        XCTAssertEqual(detailTenants(), ["z-team", "m-team", "a-team", "a-team"], "The full window sorts the same way")
        try await press("租户")
        XCTAssertEqual([browser.selection.sortColumn: browser.selection.ascending], [.tenant: false])
        XCTAssertTrue(visibleTexts(host).contains("租户 ↓"))
        XCTAssertEqual(Array(shownTenants().prefix(2)), ["a-team", "a-team"])
        XCTAssertEqual(Array(shownTenants().suffix(2)), ["m-team", "z-team"], "Zeta, Mid, Alpha")
        XCTAssertEqual(Array(detailTenants().suffix(2)), ["m-team", "z-team"])
        XCTAssertEqual(Set(detailTenants().prefix(2)), ["a-team"])
    }
}
