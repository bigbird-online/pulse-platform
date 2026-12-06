from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).parents[1]))
from pulse_stats import automation as a
from pulse_stats.automation_source import read_site, catalog
from pulse_stats import automation_source

NOW=datetime(2026,9,18,4,30,tzinfo=timezone.utc)
HASH='a'*64


ORACLE='oracle-node-1'


def source_document():
    # Oracle follows the original two nodes, which keep their positions 0 and 1.
    return dict(schema='pulse_stats_automation_sources/v1',sources=[dict(schema=a.SCHEMA,
        site=site,status='available',observed_at=NOW.isoformat(),catalog_digest=a.catalog_digest(),config_digest='a'*64,state_digest='b'*64,jobs=[])
        for site in sorted(a.SITES,key=lambda site:(site==ORACLE,site))])


def job(identifier='aki-19e4fb47ffb', enabled=True, **updates):
    result=dict(runId='run-one',definitionHash=HASH,startedAt='2026-09-18T04:00:01Z',finishedAt='2026-09-18T04:03:00Z',
        scheduledFor='2026-09-18T04:00:00Z',status='ok',executionStatus='ok',deliveryStatus='sent')
    # As the current reader states it: no template caption unless a test configures one.
    value=dict(id=identifier,owner='aki',enabled=enabled,definition_verified=True,requires_artifact=False,
        delivery='feishu_document',skip_allowed=False,template_caption=False,schedule=dict(expr='0 12 * * *',tz='Asia/Shanghai'),
        state=dict(definitionHash=HASH,activatedAt='2026-09-18T00:00:00Z',lastResult=result))
    value.update(updates)
    return value


class AutomationTests(unittest.TestCase):
    def project(self,d=None,now=NOW):
        return a.metrics(d if d is not None else source_document(),now)[0][0]['value']
    def row(self,j,now=NOW):
        d=source_document();d['sources'][0]['jobs']=[j]
        return next(r for r in self.project(d,now) if r['id']=='daily-companion')
    def test_retired_control_entries_have_no_row_and_unregistered_jobs_stay_visible(self):
        d=source_document()
        d["sources"][0]["execution_control"]=dict(automatic_enabled=False,reason="human pause",
            decision_ref="WI219",updated_at=NOW.isoformat(),
            entries={"resource:hestia":dict(owner="hestia",enabled=True),"dispatch:pulse":dict(owner="pulse",enabled=True)})
        d["sources"][0]["jobs"]=[job(identifier="new-background-entry",owner="hestia")]
        rows=self.project(d)
        self.assertFalse(any(r["reference"].startswith(("resource:","dispatch:")) for r in rows))
        self.assertFalse(any(r["title"].startswith(("资源告警","交接与巡检")) for r in rows))
        self.assertEqual(next(r for r in rows if r["reference"]=="job:new-background-entry")["status"],"未获许可")

    def test_all_confirmed_paused_remain_visible_gray_not_failed_or_completed(self):
        rows=self.project();self.assertEqual(len(rows),11)
        self.assertTrue(all(r['status']=='暂停待恢复' and r['color']=='gray' for r in rows))
        self.assertEqual(len({r['id'] for r in rows}),11)
        self.assertEqual([r['id'] for r in rows][-2:],['checkout-follow','collab-inbox'])
    def test_one_service_enables_without_ending_other_services_pause(self):
        d=source_document();d['sources'][0]['jobs']=[job()]
        rows=self.project(d)
        self.assertEqual(next(r for r in rows if r['id']=='daily-companion')['status'],'已送达')
        self.assertEqual(sum(r['status']=='暂停待恢复' for r in rows),10)
    def test_pausing_configuration_does_not_hide_a_still_running_round(self):
        self.assertEqual(self.row(job(enabled=False,current_run_live=True))['status'],'暂停后仍有运行')
    def test_mismatched_display_catalog_is_not_known_paused(self):
        d=source_document();d['sources'][0]['catalog_digest']='b'*64
        self.assertTrue(all(r['color']=='orange' for r in self.project(d)))
    def test_untyped_enabled_and_missing_source_identity_cannot_confirm_pause(self):
        d=source_document();d['sources'][0]['jobs']=[job(enabled='false')]
        self.assertTrue(all(r['color']=='orange' for r in self.project(d)))
        d=source_document();d['sources'][0].pop('config_digest')
        self.assertTrue(all(r['color']=='orange' for r in self.project(d)))
    def test_a_round_the_scheduler_refused_for_permission_is_not_run(self):
        # Relay records a refused round as ok/skipped; it never executed.
        j=job();j['state']['lastResult'].update(skipped=True,reasonCode='automatic_paused',deliveryStatus='skipped')
        row=self.row(j)
        self.assertEqual((row['color'],row['status']),('gray','未获许可'))
    def test_a_wake_job_reads_delivered_not_delivered_or_unknown(self):
        j=job(delivery='none');j['state']['lastResult'].update(skipped=True,reasonCode='wake_delivered',deliveryStatus='skipped')
        self.assertEqual((self.row(j)['color'],self.row(j)['status']),('green','已唤醒'))
        j['state']['lastResult'].update(reasonCode='wake_not_delivered',deliveryStatus='sent')
        row=self.row(j);self.assertEqual((row['color'],row['status']),('orange','未送达'));self.assertIn('已提醒负责人',row['reason'])
        j['state']['lastResult'].update(reasonCode='wake_unknown',deliveryStatus='skipped')
        row=self.row(j);self.assertEqual((row['color'],row['status']),('orange','结果未知'))
        self.assertIn('可能已送达',row['reason']);self.assertIn('确认时限内未发提醒',row['reason'])
    def test_old_errors_do_not_override_current_confirmed_pause(self):
        j=job(enabled=False);j['state']=dict(lastRunAt='2026-08-22T04:00:00Z',lastStatus='error',consecutiveErrors=65)
        self.assertEqual(self.row(j)['status'],'暂停待恢复')
    def test_missing_stale_future_corrupt_sources_never_claim_pause_or_all_good(self):
        for mode in ('missing','stale','future','duplicate','bad'):
            d=source_document()
            if mode=='missing':d['sources'].pop()
            if mode=='stale':d['sources'][0]['observed_at']=(NOW-timedelta(hours=1)).isoformat()
            if mode=='future':d['sources'][0]['observed_at']=(NOW+a.CLOCK_SKEW+timedelta(seconds=1)).isoformat()
            if mode=='duplicate':d['sources'][0]=d['sources'][1]
            if mode=='bad':d['sources'][0]['status']='unavailable'
            self.assertTrue(all(r['color']=='orange' for r in self.project(d)),mode)
    def test_a_peer_clock_slightly_ahead_still_counts_as_current(self):
        d=source_document();d['sources'][0]['observed_at']=(NOW+a.CLOCK_SKEW).isoformat()
        self.assertEqual(a.metrics(d,NOW)[1]['freshness'],'fresh')
    def test_reader_sites_are_this_node_tcloud_and_oracle(self):
        self.assertEqual(a.SITES,{'ownermac','tcloud',ORACLE})
        self.assertEqual(set(automation_source.SITES),a.SITES)
        rows=self.project()
        self.assertTrue(all(r['coverage']=='已读 3/3 个节点的任务来源' for r in rows if r['coverage']!='实际任务来源'))
    def test_native_failure_timeout_delivery_failure_not_just_an_old_exit_code(self):
        for status,execution,delivery in [('error','error','skipped'),('timeout','timeout','skipped'),('error','ok','failed')]:
            j=job();j['state']['lastResult'].update(status=status,executionStatus=execution,deliveryStatus=delivery)
            self.assertEqual(self.row(j)['color'],'red')
        j=job();j['state'].pop('lastResult');j['state']['lastStatus']='error'
        self.assertEqual(self.row(j)['color'],'orange')
    def test_running_supported_noop_and_result_missing_are_distinct(self):
        j=job(current_run_live=True);self.assertEqual(self.row(j)['status'],'执行中')
        j=job(skip_allowed=True);j['state']['lastResult'].update(skipped=True,deliveryStatus='skipped')
        self.assertEqual(self.row(j)['status'],'本轮跳过（有据）')
        def follow(summary):
            j=job('pulse-four-end-sync',owner='pulse',skip_allowed=True)
            j['state']['lastResult'].update(skipped=True,deliveryStatus='skipped')
            if summary is not None: j['state']['lastResult']['skipSummary']=summary
            d=source_document();d['sources'][0]['jobs']=[j]
            return next(r for r in self.project(d,NOW) if r['id']=='checkout-follow')
        self.assertEqual(follow('== ownermac\nbigbird-online/PULSE current\n== tcloud-node2\nbigbird-online/PULSE fast_forwarded')['status'],'已同步')
        blocked=follow('== ownermac\nowner/repo blocked (already reported): main diverged')
        self.assertEqual((blocked['color'],blocked['status']),('orange','同步受阻（已告警）'))
        self.assertEqual(follow(None)['status'],'本轮跳过（有据）')
        j=job(delivery='none');self.assertEqual((self.row(j)['color'],self.row(j)['status']),('green','已执行 · 未核验'))
        j['requires_artifact']=True;j['state']['lastResult']['artifactVerified']=True
        self.assertEqual(self.row(j)['status'],'本轮已核验')
    def test_a_slot_just_passed_is_starting_and_one_past_its_window_is_owed(self):
        # The daily slot is 12:00 Beijing (04:00Z); the receipt is yesterday's round.
        def at(read,j):
            d=source_document();d['sources'][0]['jobs']=[j]
            for source in d['sources']: source['observed_at']=read.isoformat()
            return next(r for r in self.project(d,read+timedelta(seconds=5)) if r['id']=='daily-companion')
        j=job();j['state']['activatedAt']='2026-09-17T00:00:00Z'
        j['state']['lastResult'].update(scheduledFor='2026-09-17T04:00:00Z',startedAt='2026-09-17T04:00:01Z',finishedAt='2026-09-17T04:03:00Z')
        slot=datetime(2026,9,18,4,0,tzinfo=timezone.utc)
        row=at(slot+timedelta(seconds=30),j)
        self.assertEqual((row['color'],row['status'],row['reason']),('green',a.ON_TIME_RUNNING,''))
        # The round before failed: starting, not on time.
        failed=deepcopy(j);failed['state']['lastResult'].update(status='error',executionStatus='error')
        self.assertEqual(at(slot+timedelta(seconds=30),failed)['status'],'执行中')
        row=at(slot+a.START_WINDOW+timedelta(seconds=1),j)
        self.assertEqual((row['color'],row['status']),('orange','本轮结果待核验'));self.assertIn('09-17 12:00 已结束',row['reason'])
        # Without a confirmed previous round (first slot after activation, or a
        # previous slot beyond the bounded projection) nothing is presumed to start.
        first=deepcopy(j);first['state'].pop('lastResult');first['state']['activatedAt']='2026-09-18T03:00:00Z'
        self.assertEqual(at(slot+timedelta(seconds=30),first)['status'],'结果待核验')
        monthly=deepcopy(j);monthly['schedule']=dict(expr='0 12 18 * *',tz='Asia/Shanghai')
        monthly['state']['activatedAt']='2026-07-01T00:00:00Z'
        monthly['state']['lastResult'].update(scheduledFor='2026-07-18T04:00:00Z',startedAt='2026-07-18T04:00:01Z',finishedAt='2026-07-18T04:03:00Z')
        row=at(slot+timedelta(seconds=30),monthly)
        self.assertEqual((row['color'],row['status']),('orange','本轮结果待核验'))
    def test_a_receipt_beyond_the_projection_is_not_this_round(self):
        # Monthly on the 1st; the 9/1 receipt, even a failed one, cannot speak for 10/1 when read 10/27.
        read=datetime(2026,10,27,4,0,tzinfo=timezone.utc)
        j=job(schedule=dict(expr='0 12 1 * *',tz='Asia/Shanghai'),observed_at=read.isoformat())
        j['state']['activatedAt']='2026-08-18T00:00:00Z'
        j['state']['lastResult'].update(scheduledFor='2026-09-01T04:00:00Z',startedAt='2026-09-01T04:00:01Z',
                                        finishedAt='2026-09-01T04:03:00Z')
        color,status,reason,latest,_=a.stage(j,read)
        self.assertEqual((color,status,latest),('orange','本轮结果待核验','2026-09-01T04:03:00Z'))
        self.assertIn('09-01 12:00 已结束',reason)
        j['state']['lastResult'].update(status='error',executionStatus='error')
        self.assertEqual(a.stage(j,read)[:2],('orange','本轮结果待核验'))
        # Its failure stays an unsettled round, not this round's shown failure.
        self.assertIsNone(a.shown_run(j,a.stage(j,read),read))
        # Read within eight days of 10/1 the plan settles the round again.
        early=datetime(2026,10,5,4,0,tzinfo=timezone.utc)
        self.assertIn('09-01 12:00 执行失败',a.stage(dict(j,observed_at=early.isoformat()),early)[2])
        # A plan the reader cannot parse settles no round either.
        j['state']['lastResult'].update(status='ok',executionStatus='ok',scheduledFor='2026-10-27T04:00:00Z')
        j['schedule']=dict(expr='0 12 1 JAN *',tz='Asia/Shanghai')
        self.assertEqual(a.stage(j,read)[:2],('orange','本轮结果待核验'))
    def test_configured_verify_needs_its_own_receipt_from_this_round(self):
        def check(**result):
            j=job(delivery='none',requires_verify=True);j['state']['lastResult'].update(result);return self.row(j)
        missing=check()
        self.assertEqual((missing['color'],missing['status']),('orange','结果待核验'))
        self.assertIn('已配置核验命令，本轮缺核验回执',missing['reason']);self.assertNotIn('尚未配置',missing['reason'])
        passed=check(verifyStatus='passed')
        self.assertEqual((passed['color'],passed['status']),('green','本轮已核验'));self.assertIn('核验命令',passed['reason'])
        self.assertEqual(check(artifactVerified=True)['color'],'orange')
        failed=check(status='error',executionStatus='error',verifyStatus='failed')
        self.assertEqual((failed['color'],failed['status']),('red','核验失败'))
        self.assertEqual(check(status='error',executionStatus='error')['status'],'执行失败')
        limited=check(status='error',executionStatus='error',deliveryStatus='skipped',deferred=True)
        self.assertEqual((limited['color'],limited['status']),('orange','等待重试'))
        old=check(verifyStatus='passed',scheduledFor='2026-09-17T04:00:00Z')
        self.assertEqual(old['status'],'本轮结果待核验')
        j=job(delivery='none',requires_verify=True);j['state']['lastResult'].update(verifyStatus='passed',definitionHash='b'*64)
        self.assertEqual(self.row(j)['color'],'orange')
        j=job(delivery='none',requires_artifact=True,requires_verify=True);j['state']['lastResult']['verifyStatus']='passed'
        self.assertIn('已配置产物检查，本轮缺核验回执',self.row(j)['reason'])
        j=job(delivery='none',requires_artifact=True);self.assertIn('已配置产物检查',self.row(j)['reason'])
    def test_definition_reload_old_result_and_future_result_cannot_turn_green(self):
        j=job(definition_verified=False);self.assertEqual(self.row(j)['color'],'orange')
        j=job();j['state']['lastResult']['definitionHash']='b'*64
        self.assertEqual(self.row(j)['color'],'orange')
        j=job();j['state']['lastResult']['finishedAt']='2026-09-19T04:00:00Z'
        self.assertEqual(self.row(j)['color'],'orange')
    def test_old_unfulfilled_slot_is_history_beside_the_current_round(self):
        j=job();old=deepcopy(j['state']['lastResult']);old.update(runId='old',status='error',deliveryStatus='failed',scheduledFor='2026-09-17T04:00:00Z')
        j['state']['unresolvedResults']=[old]
        row=self.row(j)
        # A later success is this round; it neither hides nor settles the earlier failure.
        self.assertEqual((row['color'],row['status']),('green','已送达'))
        self.assertIn('上期欠交 1 轮（09-17 12:00 交付失败）',row['history'])
        self.assertTrue(row['attention']);self.assertIn('不计入本期状态',row['note'])
        # History has its own fields for the query interface; the row repeats neither it nor the status.
        self.assertEqual((row['progress'],row['reason']),('',''));self.assertNotIn('history_brief',row)
        j['state']['unresolvedResults']=[];j['state']['resultHistoryIncomplete']=True
        row=self.row(j)
        self.assertEqual(row['status'],'已送达');self.assertIn('历史摘要不完整',row['history'])
        self.assertNotIn('收敛任务',row['history'])
    def test_morning_news_is_its_current_single_task(self):
        news=next(t for t in catalog()['services'] if t['id']=='morning-news')
        self.assertEqual([s['job'] for s in news['stages']],['aki-19dad28dcce'])
        d=source_document();d['sources'][2]['jobs']=[job('aki-19dad28dcce')]
        row=self.project(d)[0]
        self.assertEqual((row['color'],row['status'],row['node'],row['mapping']),('green','已送达',ORACLE,''))
    # A real multi-stage pattern: a draft stage without its own check, proven by its delivering stage.
    STAGED=('svc-draft','svc-send')
    def staged(self,*jobs,stages=None,site=0):
        cfg=deepcopy(catalog())
        cfg['services'].append(dict(id='two-stage',title='两阶段服务',owner='aki',period='daily',expectation='成稿后送达',
            stages=stages or [dict(job=self.STAGED[0],proven_by=self.STAGED[1]),dict(job=self.STAGED[1])]))
        d=source_document();d['sources'][site]['jobs']=[deepcopy(j) for j in jobs]
        with patch.object(a,'catalog',return_value=cfg):
            return next(r for r in self.project(d) if r['id']=='two-stage')
    def test_two_stages_one_row_partial_enabling_and_confirmed_delivery(self):
        first=job(self.STAGED[0],delivery='none');second=job(self.STAGED[1])
        partial=self.staged(first)
        self.assertEqual(partial['status'],'部分阶段未启用');self.assertIn('svc-send 未在任何节点配置',partial['reason'])
        self.assertEqual(self.staged(first,second)['status'],'已送达')
        # Without the map naming its proof, a draft is not inferred from a delivery.
        self.assertEqual(self.staged(first,second,stages=[dict(job=j) for j in self.STAGED])['status'],'已执行 · 未核验')
        first['state']['lastResult']['status']='error'
        self.assertEqual(self.staged(first,second)['color'],'red')
    def variants(self):
        first=job(self.STAGED[0],delivery='none');second=job(self.STAGED[1])
        yield 'draft and delivery',first,second
        first=job(self.STAGED[0],current_run_live=True);second=job(self.STAGED[1],delivery='none')
        yield 'running and unverified',first,second
        first=job(self.STAGED[0]);second=job(self.STAGED[1],delivery='none',requires_verify=True)
        second['state']['lastResult']['verifyStatus']='passed'
        yield 'delivered and verified',first,second
        first=job(self.STAGED[0]);second=job(self.STAGED[1])
        first['state']['lastResult'].update(status='timeout',executionStatus='timeout')
        second['state']['lastResult'].update(status='error',deliveryStatus='failed')
        yield 'two failures',first,second
        first=job(self.STAGED[0]);second=job(self.STAGED[1])
        second['state']['activatedAt']='2026-09-18T04:01:00Z';second['state'].pop('lastResult')
        yield 'delivered and still due',first,second
        first=job(self.STAGED[0]);second=job(self.STAGED[1],caption='text',template_caption=True)
        yield 'delivered and caption without receipt',first,second
        first=job(self.STAGED[0],delivery='none',requires_verify=True);second=job(self.STAGED[1],delivery='none',skip_allowed=True)
        first['state']['lastResult']['verifyStatus']='passed'
        second['state']['lastResult'].update(skipped=True,deliveryStatus='skipped')
        yield 'recorded with unproven notice and a silent round',first,second
        first=job(self.STAGED[0]);second=job(self.STAGED[1])
        second['state']['lastResult']['scheduledFor']='2026-09-17T04:00:00Z'
        yield 'delivered and previous round',first,second
        first=job(self.STAGED[0]);second=job(self.STAGED[1])
        first['state']['activatedAt']='2026-09-18T04:01:00Z';first['state'].pop('lastResult')
        second['state']['lastResult'].update(skipped=True,reasonCode='automatic_paused',deliveryStatus='skipped')
        yield 'still due and refused',first,second
    def test_service_result_does_not_depend_on_stage_or_source_order(self):
        from itertools import permutations
        plain=[dict(job=self.STAGED[0],proven_by=self.STAGED[1]),dict(job=self.STAGED[1])]
        notice=[dict(job=self.STAGED[0],unproven=['应发通知送达']),dict(job=self.STAGED[1])]
        results={}
        for name,first,second in self.variants():
            specs=notice if 'notice' in name else plain
            seen=set()
            for stages in permutations([first,second]):
                for order in permutations(specs):
                    for site in (0,1,2):
                        row=self.staged(*stages,stages=[dict(s) for s in order],site=site)
                        seen.add((row['color'],row['status'],row['reason']))
            self.assertEqual(len(seen),1,(name,seen))
            results[name]=next(iter(seen))[:2]
        self.assertEqual(results,{'draft and delivery':('green','已送达'),'running and unverified':('orange','执行中'),
            'delivered and verified':('green','已送达'),'two failures':('red','执行超时'),
            'delivered and still due':('green','未到时间'),'delivered and caption without receipt':('green','已送达'),
            'recorded with unproven notice and a silent round':('green','部分已核验'),
            'delivered and previous round':('orange','本轮结果待核验'),
            'still due and refused':('gray','未获许可')})
    def test_a_manual_success_does_not_make_a_still_due_stage_complete(self):
        first=job(self.STAGED[0]);second=job(self.STAGED[1],delivery='none')
        second['state']['activatedAt']='2026-09-18T04:10:00Z'
        second['state']['lastResult'].update(startedAt='2026-09-18T04:11:00Z',finishedAt='2026-09-18T04:11:30Z',
                                             deliveryStatus='skipped')
        second['state']['lastResult'].pop('scheduledFor')
        self.assertEqual(a.stage(second,NOW)[1],'未到时间')
        self.assertEqual(self.staged(first,second,stages=[dict(job=j) for j in self.STAGED])['status'],'未到时间')
    def test_final_delivery_does_not_claim_an_unverified_draft_is_current(self):
        first=job(self.STAGED[0],delivery='none',definition_verified=False)
        second=job(self.STAGED[1])
        self.assertEqual(self.staged(first,second)['color'],'orange')
    def test_invalid_unresolved_timestamp_is_not_a_confirmed_incident(self):
        j=job();prior=deepcopy(j['state']['lastResult']);prior.update(runId='old',status='error',finishedAt='future')
        j['state']['unresolvedResults']=[prior]
        row=self.row(j)
        self.assertEqual(row['status'],'已送达')
        self.assertIn('1 条未核销记录不完整，不能确认是否欠交',row['history'])
    def test_missing_oracle_keeps_known_results_and_marks_only_affected_services(self):
        d=source_document();d['sources'][0]['jobs']=[job()]
        d['sources'][2].update(status='unavailable',jobs=[])
        rows={r['id']:r for r in self.project(d)}
        companion=rows['daily-companion']
        self.assertEqual((companion['color'],companion['status']),('green','已送达'))
        self.assertIn(f'{ORACLE} · 来源不可读取',companion['progress'])
        self.assertEqual(companion['coverage'],'已读 2/3 个节点的任务来源')
        news=rows['morning-news']
        self.assertEqual((news['color'],news['status']),('orange','来源待核验'))
        self.assertIn(ORACLE,news['reason'])
        self.assertFalse(any(r['status']=='待恢复' for r in rows.values()))
        disabled=job('aki-19dad28dcce',enabled=False)
        d['sources'][0]['jobs'].append(disabled)
        self.assertEqual(next(r for r in self.project(d) if r['id']=='morning-news')['status'],'来源待核验')
    def test_duplicate_enabled_copy_and_wrong_owner_are_unknown_not_merged(self):
        d=source_document();d['sources'][0]['jobs']=[job()];d['sources'][1]['jobs']=[job()]
        self.assertEqual(self.project(d)[1]['status'],'运行归属冲突')
        self.assertEqual(self.row(job(owner='other'))['status'],'运行归属冲突')
    def test_daily_weekly_activation_and_day_boundary(self):
        last,nxt,known=a.slots('0 16 * * 0','Asia/Shanghai',NOW.isoformat(),'2026-09-18T00:00:00Z')
        self.assertIsNone(last);self.assertTrue(known);self.assertEqual(nxt.isoformat(),'2026-09-20T08:00:00+00:00')
        j=job();j['state']['activatedAt']='2026-09-18T04:01:00Z';j['state'].pop('lastResult')
        self.assertEqual(self.row(j)['status'],'未到时间')
        self.assertEqual(a.stage(job(),NOW+timedelta(days=1))[1],'本轮结果待核验')
    def test_live_collector_is_independent_of_cost_and_retains_history(self):
        from Stats.exporter.tests.test_live import LiveFixture,FakeRunner,systemd_result,CommandResult
        with tempfile.TemporaryDirectory() as temp:
            fixture=LiveFixture(Path(temp))
            fixture.paths=replace(fixture.paths,retire_legacy_probes=True)
            fixture.registry.write_text(json.dumps({'schema_version':1,'sources':[{'source':'hestia-p0-probe','enabled':True,'max_age_seconds':1500}]}))
            fixture.heartbeats.write_text(json.dumps({'hestia-p0-probe':{'receivedAt':NOW.isoformat()}}))
            fixture.ledger.unlink()
            service=fixture.service(FakeRunner(ack=CommandResult(1,"retired"),systemd=systemd_result()),now=NOW,automation_fetch=source_document)
            document=json.loads(service.render_json())
            tasks=next(r for r in document['metrics'] if r['id']==a.METRIC_ID)
            self.assertEqual(len(tasks['value']),11)
            self.assertFalse(any(m['id']=='automation.collaboration_contracts' for m in document['metrics']))
            self.assertFalse(any(s['id']=='ack-probe' for s in document['provenance']['sources']))



class ServiceMapTests(unittest.TestCase):
    """One service map names each job once; facts that disagree with it are named, not tidied."""
    def rows(self,d,cfg=None,now=NOW):
        with patch.object(a,'catalog',return_value=cfg or catalog()):
            return {r['id']:r for r in a.metrics(d,now)[0][0]['value']}
    def test_shipped_map_is_consistent_and_each_difference_is_named(self):
        self.assertEqual(automation_source.check_catalog(catalog()),[])
        cfg=deepcopy(catalog())
        cfg['services'][1]['stages'].append(dict(job='aki-19dad28dcce'))
        cfg['services'][2]['stages'].append(dict(job='aki-collab-inbox'))
        cfg['services'][3]['stages'][0]['proven_by']='elsewhere'
        cfg['services'].append(deepcopy(cfg['services'][4]))
        diffs=automation_source.check_catalog(cfg)
        self.assertIn('任务 aki-19dad28dcce 同时映射到服务 morning-news 与 daily-companion',diffs)
        self.assertIn('任务 aki-collab-inbox 同时属于服务 s1-daily 与家族 collab-inbox',diffs)
        self.assertTrue(any('由本服务外的 elsewhere 证明' in d for d in diffs))
        self.assertIn('服务 id 缺失或重复：oikos-daily',diffs)
        with patch.object(automation_source.json,'loads',return_value=cfg), self.assertRaisesRegex(ValueError,'映射校验失败'):
            automation_source.catalog()
    def test_a_new_family_folds_by_the_map_without_code(self):
        cfg=deepcopy(catalog())
        cfg['families'].append(dict(cfg['families'][0],id='heartbeat',title='心跳',pattern='([a-z][a-z0-9]*)-heartbeat'))
        d=source_document();d['sources'][1]['jobs']=[job('hestia-heartbeat',owner='hestia',delivery='none',skip_allowed=True)]
        d['sources'][1]['jobs'][0]['state']['lastResult'].update(skipped=True,deliveryStatus='skipped')
        rows=self.rows(d,cfg)
        self.assertEqual(rows['heartbeat']['title'],'心跳 · 1 个 Agent')
        self.assertFalse(any(k.startswith('job:') for k in rows))
    def test_duplicate_owner_retired_and_permission_differences(self):
        d=source_document();d['sources'][0]['jobs']=[job()];d['sources'][2]['jobs']=[job()]
        row=self.rows(d)['daily-companion']
        self.assertEqual(row['status'],'运行归属冲突')
        self.assertIn('aki-19e4fb47ffb 在 oracle-node-1、tcloud 同时启用',row['mapping'])
        d=source_document();d['sources'][0]['jobs']=[job(owner='amanda')]
        self.assertIn('负责人：目录为 aki，tcloud 实际为 amanda',self.rows(d)['daily-companion']['reason'])
        d=source_document();d['sources'][2]['jobs']=[job('aki-19dad28dcce'),job('aki-19da9ee9105')]
        row=self.rows(d)['morning-news']
        self.assertEqual((row['color'],row['status']),('orange','映射待核对'))
        self.assertIn('已退役的 aki-19da9ee9105 仍在 oracle-node-1 启用',row['mapping'])
        self.assertNotIn('job:oracle-node-1:aki-19da9ee9105',self.rows(d))
        d=source_document();d['sources'][2]['jobs']=[job()]
        d['sources'][2]['execution_control']=dict(automatic_enabled=True,reason='r',decision_ref='d',updated_at=NOW.isoformat(),entries={})
        row=self.rows(d)['daily-companion']
        self.assertEqual((row['color'],row['status']),('gray','未获许可'))
        self.assertIn('执行登记缺 job:aki-19e4fb47ffb',row['reason'])
    def test_migration_keeps_the_old_nodes_failures_as_history(self):
        moved=job();old=job(enabled=False);failed=deepcopy(old['state']['lastResult'])
        failed.update(runId='tcloud-run',status='error',deliveryStatus='failed',scheduledFor='2026-09-17T04:00:00Z')
        old['state']['unresolvedResults']=[failed]
        d=source_document();d['sources'][0]['jobs']=[old];d['sources'][2]['jobs']=[moved]
        row=self.rows(d)['daily-companion']
        self.assertEqual((row['color'],row['status'],row['node']),('green','已送达',ORACLE))
        self.assertIn('tcloud · aki-19e4fb47ffb · 上期欠交 1 轮（09-17 12:00 交付失败）',row['history'])
    def test_definition_switch_keeps_old_definition_results_apart(self):
        j=job();old=deepcopy(j['state']['lastResult']);old.update(runId='old',definitionHash='b'*64,status='error',scheduledFor='2026-09-17T04:00:00Z')
        j['state']['unresolvedResults']=[old]
        d=source_document();d['sources'][2]['jobs']=[j]
        row=self.rows(d)['daily-companion']
        self.assertEqual(row['status'],'已送达');self.assertIn('旧定义未核销 1 轮',row['history'])
        j['state']['lastResult']['definitionHash']='b'*64
        self.assertEqual(self.rows(d)['daily-companion']['status'],'结果待核验')
    def test_rows_stay_scalar_for_the_app(self):
        d=source_document();j=job();j['state']['resultHistoryIncomplete']=True;d['sources'][2]['jobs']=[j]
        for row in self.rows(d).values():
            self.assertTrue(all(v is None or isinstance(v,(str,bool,int,float)) for v in row.values()),row['id'])


class CompleteResultTests(unittest.TestCase):
    """Each stage is judged by the producer receipts its own completion needs."""
    def row(self,jobs,service,site=2):
        d=source_document();d['sources'][site]['jobs']=jobs
        return next(r for r in a.metrics(d,NOW)[0][0]['value'] if r['id']==service)
    def test_oikos_record_and_silent_triage_do_not_settle_the_owed_notice(self):
        daily=job('hestia-19f9254e179',owner='hestia',delivery='none',requires_verify=True)
        daily['state']['lastResult']['verifyStatus']='passed'
        triage=job('hestia-19f9254e40c',owner='hestia',delivery='none',skip_allowed=True,requires_verify=True)
        triage['state']['lastResult'].update(skipped=True,deliveryStatus='skipped',skipSummary='ALERT_GATE_SKIP')
        row=self.row([daily,triage],'oikos-daily',site=1)
        self.assertEqual((row['color'],row['status']),('green','部分已核验'))
        # The standing gap is one sentence of the row's own reason, after this round's fact.
        self.assertEqual(row['reason'],'核验命令本轮通过；应发通知送达没有生产者回执，只能确认已核验的部分');self.assertNotIn('gap',row)
        self.assertEqual(row['progress'],'ownermac · hestia-19f9254e179 · 部分已核验\nownermac · hestia-19f9254e40c · 本轮跳过（有据）')
        daily['state']['lastResult'].update(status='error',executionStatus='error',verifyStatus='failed')
        self.assertEqual(self.row([daily,triage],'oikos-daily',site=1)['status'],'核验失败')
    def test_caption_gap_does_not_hide_a_missing_configured_check(self):
        for key in ('requires_verify','requires_artifact'):
            r=self.row([job(caption='text',template_caption=True,**{key:True})],'daily-companion')
            self.assertEqual((r['color'],r['status']),('orange','结果待核验'),key)
        j=job(caption='text',template_caption=True,requires_verify=True);j['state']['lastResult']['verifyStatus']='passed'
        r=self.row([j],'daily-companion')
        self.assertEqual((r['color'],r['status']),('green','文档已送达'));self.assertIn('核验命令本轮通过',r['reason'])
    def test_document_caption_is_part_of_the_delivery(self):
        def status(**updates):
            r=self.row([job(**updates)],'daily-companion');return r['color'],r['status'],r['reason']
        self.assertEqual(status(caption='text',template_caption=True),('green','文档已送达','本轮未读到飞书说明文字回执，只能确认文档送达'))
        self.assertEqual(status(caption='file'),('green','已送达',''))
        self.assertEqual(status(delivery='telegram_document',caption='text',template_caption=True),('green','已送达',''))
        # One stage is the row itself: no stage line repeats it.
        self.assertEqual(self.row([job(caption='text',template_caption=True)],'daily-companion')['progress'],'')
        j=job(caption='file');j['state']['lastResult'].update(status='error',deliveryStatus='failed')
        self.assertEqual(self.row([j],'daily-companion')['status'],'交付失败')
    def test_the_feishu_caption_receipt_settles_the_whole_delivery(self):
        def status(**result):
            j=job(caption='text',template_caption=True);j['state']['lastResult'].update(result)
            r=self.row([j],'daily-companion');return r['color'],r['status'],r['reason']
        self.assertEqual(status(captionStatus='sent'),('green','已送达',''))
        # Relay fails the run when the caption is not sent after the document.
        self.assertEqual(status(status='error',deliveryStatus='failed',captionStatus='failed'),
                         ('red','交付失败','文档已发出，说明文字发送失败'))
        self.assertEqual(status(captionStatus='failed'),('red','交付失败','文档已发出，说明文字发送失败'))
        # A round recorded before Relay kept the caption receipt reads as before.
        self.assertEqual(status(),('green','文档已送达','本轮未读到飞书说明文字回执，只能确认文档送达'))
    def test_a_template_caption_beside_a_caption_file_still_needs_its_receipt(self):
        def status(template,caption='file',**result):
            j=job(caption=caption,template_caption=template)
            if template is None: j.pop('template_caption')
            if caption is None: j.pop('caption')
            j['state']['lastResult'].update(result)
            r=self.row([j],'daily-companion');return r['color'],r['status'],r['reason']
        gap=('green','文档已送达','本轮未读到飞书说明文字回执，只能确认文档送达')
        # Current reader, older scheduler: the template caption has no receipt.
        self.assertEqual(status(True),gap)
        # Current reader and scheduler.
        self.assertEqual(status(True,captionStatus='sent'),('green','已送达',''))
        self.assertEqual(status(True,status='error',deliveryStatus='failed',captionStatus='failed'),
                         ('red','交付失败','文档已发出，说明文字发送失败'))
        # The current reader states there is no template caption: the delivery receipt is whole.
        self.assertEqual(status(False),('green','已送达',''))
        self.assertEqual(status(False,caption=None),('green','已送达',''))
        # An older reader states nothing about the template: whatever caption kind it
        # names, or none, a missing template receipt is short of evidence.
        for kind in ('file','text',None):
            self.assertEqual(status(None,caption=kind),gap,kind)
        # Where that round does hold the template's receipt, the receipt decides.
        self.assertEqual(status(None,captionStatus='sent'),('green','已送达',''))
        self.assertEqual(status(None,captionStatus='failed'),('red','交付失败','文档已发出，说明文字发送失败'))
        # Telegram carries the template caption on the document itself.
        j=job(delivery='telegram_document',caption='file',template_caption=True)
        self.assertEqual(self.row([j],'daily-companion')['status'],'已送达')
    def test_delivery_with_a_configured_verify_needs_its_receipt(self):
        j=job('aki-19dad28dcce',requires_verify=True)
        self.assertEqual(self.row([j],'morning-news')['status'],'结果待核验')
        j['state']['lastResult']['verifyStatus']='passed'
        row=self.row([j],'morning-news')
        self.assertEqual(row['status'],'已送达');self.assertIn('核验命令本轮通过',row['reason'])
    def test_previous_round_failure_is_not_this_rounds_result(self):
        j=job();j['state']['lastResult'].update(status='error',deliveryStatus='failed',scheduledFor='2026-09-17T04:00:00Z')
        j['state']['unresolvedResults']=[deepcopy(j['state']['lastResult'])]
        row=self.row([j],'daily-companion')
        self.assertEqual((row['color'],row['status']),('orange','本轮结果待核验'))
        self.assertIn('上一轮（09-17 12:00 交付失败）',row['reason'])
        self.assertIn('上期欠交 1 轮',row['history'])
        j['state']['lastResult']['scheduledFor']='2026-09-18T04:00:00Z'
        j['state']['unresolvedResults'][0]['scheduledFor']='2026-09-18T04:00:00Z'
        row=self.row([j],'daily-companion')
        self.assertEqual((row['color'],row['history']),('red',''))
    def test_convergent_success_proves_the_present_not_the_truncated_past(self):
        j=job('pulse-four-end-sync',owner='pulse',skip_allowed=True,delivery='none',convergent=True)
        j['state']['lastResult'].update(skipped=True,deliveryStatus='skipped',skipSummary='bigbird-online/PULSE current')
        j['state']['resultHistoryIncomplete']=True
        row=self.row([j],'checkout-follow',site=1)
        self.assertEqual((row['color'],row['status']),('green','已同步'))
        self.assertIn('收敛任务的成功轮重读全部状态，只证明现态，不补证更早欠交',row['history'])
        self.assertTrue(row['attention'])
    def test_reader_names_the_caption_and_convergence(self):
        reader=SiteReaderTests('test_empty_configuration_is_known_empty_not_missing');reader.setUp();self.addCleanup(reader.tmp.cleanup)
        base=dict(enabled=True,owner='aki',schedule=dict(expr='0 12 * * *',tz='Asia/Shanghai'))
        jobs=[dict(base,id='a-file',delivery=dict(mode='feishu_document',captionPath='x.txt',caption='c')),
              dict(base,id='a-text',delivery=dict(mode='feishu_document',caption='c'),convergent=True),
              dict(base,id='a-blank',delivery=dict(mode='feishu_document',caption='  ')),
              dict(base,id='a-plain',delivery=dict(mode='feishu_document',caption='')),
              dict(base,id='a-none',delivery=dict(mode='announce',caption='c'))]
        reader.config.write_text(json.dumps(dict(version=2,jobs=jobs)))
        reader.state.write_text(json.dumps(dict(version=1,jobs={'a-text':dict(lastResult=dict(runId='r',captionStatus='sent'))})))
        read={j['id']:j for j in reader.read()['jobs']}
        self.assertEqual((read['a-file']['caption'],read['a-text']['caption']),('file','text'))
        # The template caption is stated on its own, true or false, beside a caption file too.
        self.assertEqual({k:read[k]['template_caption'] for k in read},
                         {'a-file':True,'a-text':True,'a-blank':True,'a-plain':False,'a-none':False})
        # Relay sends any non-empty template, a whitespace-only one included.
        self.assertEqual(read['a-blank']['caption'],'text');self.assertNotIn('caption',read['a-plain'])
        # The caption's own receipt is read beside the delivery's; the text never is.
        self.assertEqual(read['a-text']['state']['lastResult']['captionStatus'],'sent')
        self.assertNotIn('caption',read['a-none'])
        self.assertEqual((read['a-text']['convergent'],read['a-file']['convergent']),(True,False))


class HistoryScopeTests(unittest.TestCase):
    """Unsettled rounds outside this round's judged copy stay visible, wherever they are kept."""
    def failed(self,j,slot='2026-09-18T04:00:00Z'):
        j['state']['lastResult'].update(runId='run-'+slot,status='error',deliveryStatus='failed',scheduledFor=slot)
        j['state']['unresolvedResults']=[deepcopy(j['state']['lastResult'])]
        return j
    def rows(self,d):
        return {r['id']:r for r in a.metrics(d,NOW)[0][0]['value']}
    def test_a_deleted_retired_job_keeps_its_scheduler_history(self):
        reader=SiteReaderTests('test_empty_configuration_is_known_empty_not_missing');reader.setUp();self.addCleanup(reader.tmp.cleanup)
        owed=self.failed(job('aki-19da9ee9105'))['state']['unresolvedResults'][0]
        reader.state.write_text(json.dumps(dict(version=1,jobs={'aki-19da9ee9105':dict(definitionHash=HASH,unresolvedResults=[owed]),'other-deleted':dict(unresolvedResults=[owed])})))
        value=reader.read()
        self.assertEqual([j['id'] for j in value['jobs']],['aki-19da9ee9105'])
        self.assertTrue(value['jobs'][0]['retired_state_only']);self.assertFalse(value['jobs'][0]['enabled'])
        d=source_document();d['sources'][0]['jobs']=value['jobs']
        row=self.rows(d)['morning-news']
        self.assertIn('tcloud · aki-19da9ee9105 · 上期欠交 1 轮（09-18 12:00 交付失败）（已退役任务）',row['history'])
        self.assertTrue(row['attention'])
        self.assertFalse(any(k.startswith('job:') for k in self.rows(d)))
        d['sources'][2].update(status='unavailable',jobs=[])
        self.assertIn('oracle-node-1 来源不可读取：已退役任务aki-19da9ee9105的历史欠交不可得',self.rows(d)['morning-news']['history'])
    def test_an_unjudged_copy_keeps_its_current_round_failure(self):
        d=source_document()
        d['sources'][0]['jobs']=[self.failed(job(enabled=False)),self.failed(job('aki-19da9ee9105',enabled=False))]
        d['sources'][2]['jobs']=[job()]
        rows=self.rows(d)
        companion=rows['daily-companion']
        self.assertEqual((companion['status'],companion['node']),('已送达',ORACLE))
        self.assertIn('tcloud · aki-19e4fb47ffb · 上期欠交 1 轮（09-18 12:00 交付失败）',companion['history'])
        self.assertNotIn('oracle-node-1 · aki-19e4fb47ffb',companion['history']);self.assertTrue(companion['attention'])
        self.assertIn('tcloud · aki-19da9ee9105 · 上期欠交 1 轮',rows['morning-news']['history'])
        # The judged copy's own current failure is this round, not history.
        d['sources'][2]['jobs']=[self.failed(job())]
        companion=self.rows(d)['daily-companion']
        self.assertEqual(companion['color'],'red');self.assertNotIn('oracle-node-1',companion['history'])
    def test_a_failure_the_row_does_not_show_stays_in_history(self):
        def companion(*copies):
            d=source_document()
            for site,j in copies:d['sources'][site]['jobs'].append(j)
            return self.rows(d)['daily-companion']
        for name,updates in (('unverified',dict(definition_verified=False)),('running',dict(current_run_live=True))):
            row=companion((2,self.failed(job(**updates))))
            self.assertNotEqual(row['color'],'red',name)
            self.assertIn('上期欠交 1 轮（09-18 12:00 交付失败）',row['history'],name);self.assertTrue(row['attention'],name)
        row=companion((0,self.failed(job())),(2,self.failed(job())))
        self.assertEqual(row['status'],'运行归属冲突')
        self.assertIn('tcloud · aki-19e4fb47ffb · 上期欠交',row['history']);self.assertIn('oracle-node-1 · aki-19e4fb47ffb · 上期欠交',row['history'])
        row=companion((2,self.failed(job(owner='amanda'))))
        self.assertEqual(row['status'],'运行归属冲突');self.assertIn('上期欠交 1 轮',row['history'])
        # A missing node still shows the readable copy's failure, so it is this round.
        d=source_document();d['sources'][2]['jobs']=[self.failed(job())];d['sources'][0].update(status='unavailable')
        row=self.rows(d)['daily-companion']
        self.assertEqual((row['color'],row['history']),('red',''))
        self.assertIn('tcloud 来源不可读取：已退役任务',self.rows(d)['morning-news']['history'])
    def test_folded_members_keep_history_unless_their_failure_is_shown(self):
        def inbox(**updates):
            j=self.failed(inbox_job('aki-collab-inbox','aki','2026-09-18T04:20:00Z','2026-09-18T04:21:00Z',**updates),'2026-09-18T04:20:00Z')
            d=source_document();d['sources'][0]['jobs']=[j]
            return self.rows(d)['collab-inbox']
        shown=inbox()
        self.assertEqual((shown['color'],shown['history']),('red',''))
        for updates in (dict(definition_verified=False),dict(enabled=False)):
            row=inbox(**updates)
            self.assertIn('Aki · tcloud · aki-collab-inbox · 上期欠交 1 轮',row['history'],updates);self.assertTrue(row['attention'])
    def test_unpermitted_withdrawn_and_stopped_jobs_keep_their_history(self):
        def rows(entries,**updates):
            j=self.failed(job('hestia-heartbeat',owner='hestia',delivery='none',**updates))
            d=source_document();d['sources'][0]['jobs']=[j]
            d['sources'][0]['execution_control']=dict(automatic_enabled=True,reason='r',decision_ref='d',updated_at=NOW.isoformat(),entries=entries)
            return self.rows(d)
        for name,entries in (('missing',{}),('withdrawn',{'job:hestia-heartbeat':dict(owner='hestia',enabled=False)})):
            row=rows(entries)['job:tcloud:hestia-heartbeat']
            self.assertEqual((row['color'],row['status']),('gray','未获许可'),name)
            self.assertEqual(row['history'],'tcloud · hestia-heartbeat · 上期欠交 1 轮（09-18 12:00 交付失败）',name)
            self.assertEqual(row['progress'],'',name)
            self.assertTrue(row['attention'],name);self.assertIn('不计入本期状态',row['note'],name)
        row=rows({})['job:tcloud:hestia-heartbeat']
        incomplete=job('hestia-heartbeat',owner='hestia',delivery='none');incomplete['state']['resultHistoryIncomplete']=True
        d=source_document();d['sources'][0]['jobs']=[incomplete]
        d['sources'][0]['execution_control']=dict(automatic_enabled=True,reason='r',decision_ref='d',updated_at=NOW.isoformat(),entries={})
        self.assertIn('历史摘要不完整',self.rows(d)['job:tcloud:hestia-heartbeat']['history'])
        stopped=rows({},enabled=False)['job:tcloud:hestia-heartbeat']
        self.assertEqual((stopped['status'],stopped['attention']),('已停用',True));self.assertIn('上期欠交 1 轮',stopped['history'])
        self.assertEqual((stopped['category'],stopped['category_origin_title'],stopped['reason']),('inactive','报告与复盘',''))
        permitted=rows({'job:hestia-heartbeat':dict(owner='hestia',enabled=True)})['job:tcloud:hestia-heartbeat']
        self.assertEqual((permitted['color'],permitted['history']),('red',''))
    def test_folded_and_uncatalogued_rows_show_history_on_expanding(self):
        inbox=inbox_job('aki-collab-inbox','aki','2026-09-18T04:20:00Z','2026-09-18T04:21:00Z')
        prior=deepcopy(inbox['state']['lastResult'])
        prior.update(runId='prior',status='error',skipped=False,deliveryStatus='failed',scheduledFor='2026-09-18T04:00:00Z',
                     startedAt='2026-09-18T04:00:01Z',finishedAt='2026-09-18T04:01:00Z')
        inbox['state']['unresolvedResults']=[prior]
        other=job('hestia-heartbeat',owner='hestia',delivery='none');other['state']['unresolvedResults']=[deepcopy(prior)]
        d=source_document();d['sources'][0]['jobs']=[inbox,other]
        d['sources'][0]['execution_control']=dict(automatic_enabled=True,reason='r',decision_ref='d',updated_at=NOW.isoformat(),
            entries={'job:aki-collab-inbox':dict(owner='aki',enabled=True),'job:hestia-heartbeat':dict(owner='hestia',enabled=True)})
        rows=self.rows(d)
        row=rows['collab-inbox']
        self.assertEqual((row['color'],row['status']),('green','12:21 全部按时'))
        self.assertEqual(row['history'],'Aki · tcloud · aki-collab-inbox · 上期欠交 1 轮（09-18 12:00 交付失败）')
        self.assertEqual(row['progress'],'');self.assertTrue(row['attention'])
        other=rows['job:tcloud:hestia-heartbeat']
        self.assertEqual((other['history'],other['progress']),('tcloud · hestia-heartbeat · 上期欠交 1 轮（09-18 12:00 交付失败）',''))


def inbox_job(identifier, owner, started, finished, **updates):
    result=job(identifier,owner=owner,delivery='none',skip_allowed=True,schedule=dict(expr='*/20 * * * *',tz='Asia/Shanghai'),**updates)
    result['state']['lastResult'].update(startedAt=started,finishedAt=finished,scheduledFor='2026-09-18T04:20:00Z',
                                         deliveryStatus='skipped',skipped=True)
    return result


class CollaborationInboxTests(unittest.TestCase):
    AGENTS=('aki','amanda','hestia','pulse')
    def setUp(self):
        self.document=source_document()
        self.assertEqual(self.document['sources'][1]['site'],'ownermac')
        self.document['sources'][1]['execution_control']=dict(automatic_enabled=True,reason='逐项登记',
            decision_ref='WI422',updated_at=NOW.isoformat(),
            entries={f'job:{agent}-collab-inbox':dict(owner=agent,enabled=True) for agent in self.AGENTS})
        self.document['sources'][1]['jobs']=[inbox_job(f'{agent}-collab-inbox',agent,'2026-09-18T04:20:00Z',
            f'2026-09-18T04:2{i}:00Z') for i,agent in enumerate(self.AGENTS)]
    def project(self, now=NOW):
        rows=a.metrics(self.document,now)[0][0]['value']
        return next(r for r in rows if r['id']=='collab-inbox'),rows
    def test_every_inbox_job_folds_into_one_row_and_never_into_new_task_rows(self):
        row,rows=self.project()
        self.assertEqual(row['title'],'协作收件箱巡检 · 4 个 Agent')
        self.assertEqual((row['color'],row['status'],row['attention']),('green','12:23 全部按时',False))
        # A calm family says nothing its status has not said.
        self.assertEqual((row['progress'],row['reason']),('',''))
        self.assertFalse(any('collab-inbox' in r['id'] and r['id']!='collab-inbox' for r in rows))
        self.assertFalse(any(r['title'].startswith('新增任务') for r in rows))
    def test_a_family_is_inactive_only_when_no_member_runs(self):
        def refuse(j):
            j['state']['lastResult'].update(skipped=True,reasonCode='automatic_paused',skipSummary=None)
            j['state']['lastResult'].pop('executionStatus',None)
        jobs=self.document['sources'][1]['jobs']=self.document['sources'][1]['jobs'][:3]
        refuse(jobs[0])
        row,_=self.project()
        self.assertEqual(row['title'],'协作收件箱巡检 · 3 个 Agent')
        self.assertEqual((row['color'],row['status']),('gray',f'{self.AGENTS[0].capitalize()} 未获许可'))
        self.assertEqual((row['category'],row['category_title'],row['category_origin_title']),('patrol','巡检与异常处理',''))
        self.assertNotIn('idle',row)
        for j in jobs[1:]: refuse(j)
        row,_=self.project()
        self.assertEqual((row['color'],row['status']),('gray','3 个 Agent 未获许可'))
        self.assertEqual((row['category'],row['category_title'],row['category_origin_title']),('inactive','未激活','巡检与异常处理'))
    def test_agents_not_yet_at_their_first_slot_are_counted_apart(self):
        # Two Agents were enabled at 12:25; their first */20 slot is 12:40.
        for j in self.document['sources'][1]['jobs'][2:]:
            j['state'].pop('lastResult');j['state']['activatedAt']='2026-09-18T04:25:00Z'
        row,_=self.project()
        self.assertEqual((row['color'],row['status'],row['reason']),('green','2 个 Agent 未到时间','Hestia、Pulse 启用后第一轮尚未到点'))
        self.assertEqual(row['last_result_at'],'2026-09-18T04:21:00Z')
    def test_a_long_plan_beyond_the_projection_is_to_be_checked_not_due(self):
        # Enabled 8/18, monthly on the 1st at 12:00; 9/1 has its receipt, 10/1 has none; read 10/27.
        read=datetime(2026,10,27,4,0,tzinfo=timezone.utc)
        for source in self.document['sources']: source['observed_at']=read.isoformat()
        for j in self.document['sources'][1]['jobs']:
            j['schedule']=dict(expr='0 12 1 * *',tz='Asia/Shanghai');j['state']['activatedAt']='2026-08-18T00:00:00Z'
            j['state']['lastResult'].update(scheduledFor='2026-09-01T04:00:00Z',startedAt='2026-09-01T04:00:01Z',
                                            finishedAt='2026-09-01T04:01:00Z')
        row,_=self.project(read)
        self.assertEqual((row['color'],row['status'],row['attention']),('orange','4 个 Agent 本轮结果待核验',True))
        self.assertNotIn(a.DUE,row['status']);self.assertNotIn('第一轮尚未到点',row['reason'])
        self.assertIn('不能确认本轮时点',row['reason']);self.assertIn('09-01 12:00',row['reason'])
        # Without any receipt the row is still to be checked, never presumed before its first slot.
        for j in self.document['sources'][1]['jobs']: j['state'].pop('lastResult')
        row,_=self.project(read)
        self.assertEqual((row['color'],row['status']),('orange','4 个 Agent 结果待核验'))
        self.assertIn('八天计划投影内找不到已到时点',row['reason'])
        # Enabled 10/20, the scan reaches activation with no slot: the first round is truly ahead.
        for j in self.document['sources'][1]['jobs']: j['state']['activatedAt']='2026-10-20T00:00:00Z'
        row,_=self.project(read)
        self.assertEqual((row['color'],row['status'],row['reason']),('green',a.DUE,'Aki、Amanda、Hestia、Pulse 启用后第一轮尚未到点'))
        self.assertEqual(row['next_at'],'2026-11-01T04:00:00+00:00')
        # So is one whose first slot lies beyond the forward projection: confirmed, its time unknown.
        for j in self.document['sources'][1]['jobs']: j['schedule']['expr']='0 12 25 12 *'
        row,_=self.project(read)
        self.assertEqual((row['color'],row['status'],row['next_at']),('green',a.DUE,None))
        # An unknown activation confirms nothing.
        for j in self.document['sources'][1]['jobs']: j['state'].pop('activatedAt')
        row,_=self.project(read)
        self.assertEqual((row['color'],row['status']),('orange','4 个 Agent 结果待核验'))
    def test_detail_names_only_late_or_failed_agents(self):
        jobs=self.document['sources'][1]['jobs']
        jobs[0]['state']['lastResult'].update(status='error',executionStatus='error')
        jobs[1]['state']['lastResult']['scheduledFor']='2026-09-18T03:00:00Z'
        jobs[2]['current_run_live']=True
        row,_=self.project()
        self.assertEqual((row['color'],row['status'],row['attention']),('red','1 个 Agent 有失败，1 个待核验',True))
        self.assertEqual(row['progress'],'Aki · ownermac · 执行失败\nAmanda · ownermac · 本轮结果待核验')
        self.assertNotIn('Hestia',row['progress']);self.assertNotIn('Pulse',row['progress'])
        jobs[0]['state']['lastResult'].update(status='ok',executionStatus='ok')
        row,_=self.project()
        self.assertEqual((row['color'],row['status']),('orange','Amanda 本轮结果待核验'))
    def test_unverified_evidence_is_never_summarized_as_late_or_failed(self):
        jobs=self.document['sources'][1]['jobs']
        for j in jobs:
            j.update(definition_verified=False,definition_reason='缺少定义校验依赖：工具链登记的 Node 不可用。')
        row,_=self.project()
        self.assertEqual((row['color'],row['status']),('orange','4 个 Agent 配置待核验'))
        self.assertNotIn('未按时',row['reason']);self.assertNotIn('失败',row['reason'])
        self.assertIn('配置待核验',row['reason']);self.assertIn('缺少定义校验依赖',row['reason'])
        self.assertEqual(row['progress'].count('配置待核验'),4)
    def test_mixed_problems_are_named_separately_and_failure_only_where_proven(self):
        jobs=self.document['sources'][1]['jobs']
        jobs[0]['state']['lastResult'].update(status='error',executionStatus='error')
        jobs[1]['definition_verified']=False
        jobs[2]['definition_verified']=False
        jobs[3]['current_run_live']=True
        row,_=self.project()
        self.assertEqual((row['color'],row['status']),('red','1 个 Agent 有失败，2 个待核验'))
        self.assertEqual(row['reason'],'1 个 Agent 有失败证据，2 个证据待核验：执行失败 1 个；配置待核验 2 个。')
        self.assertNotIn('Pulse',row['progress'])
        jobs[0]['state']['lastResult'].update(status='ok',executionStatus='ok')
        jobs[1]['state']['lastResult']['scheduledFor']='2026-09-18T03:00:00Z';jobs[1]['definition_verified']=True
        row,_=self.project()
        self.assertEqual((row['color'],row['status']),('orange','2 个 Agent 待核验'))
        self.assertEqual(row['reason'],'2 个 Agent 证据待核验，尚无失败证据：本轮结果待核验 1 个；配置待核验 1 个。')
        self.document['sources'][0]['status']='unavailable'
        row,_=self.project()
        self.assertEqual((row['color'],row['status']),('orange','来源待核验'))
        self.assertIn('尚无失败证据',row['reason']);self.assertIn('tcloud 来源不可读取',row['reason'])
    def test_thirteen_agents_report_failed_and_unverified_counts_separately(self):
        agents = [f'agent{i}' for i in range(13)]
        site = self.document['sources'][1]
        site.pop('execution_control')
        site['jobs'] = [inbox_job(f'{owner}-collab-inbox', owner,
            '2026-09-18T04:20:00Z', '2026-09-18T04:21:00Z', definition_verified=False)
            for owner in agents]
        row, _ = self.project()
        self.assertEqual((row['color'], row['status']), ('orange', '13 个 Agent 配置待核验'))
        first = site['jobs'][0]
        first['definition_verified'] = True
        first['state']['lastResult'].update(status='error', executionStatus='error')
        row, _ = self.project()
        self.assertEqual(row['status'], '1 个 Agent 有失败，12 个待核验')
        self.assertIn('1 个 Agent 有失败证据，12 个证据待核验', row['reason'])
        self.assertIn('配置待核验 12 个', row['reason'])
        self.assertEqual(row['progress'].count('配置待核验'), 12)
        self.assertEqual(row['progress'].count('执行失败'), 1)
        for j in site['jobs']:
            j['definition_verified'] = True
            j['state']['lastResult'].update(status='error', executionStatus='error')
        row, _ = self.project()
        self.assertEqual((row['color'], row['status']), ('red', '13 个 Agent 执行失败'))
        # Distinct proven failure types still count only the failed Agents.
        first['state']['lastResult']['status'] = 'timeout'
        row, _ = self.project()
        self.assertEqual(row['status'], '13 个 Agent 有失败')
        for j in site['jobs']:
            j['current_run_live'] = True
        row, _ = self.project()
        self.assertFalse(row['attention'])
        self.assertNotIn('失败', row['status'])
        self.assertNotIn('待核验', row['status'])

    def test_paused_conflicting_and_unreadable_sources_are_not_all_on_time(self):
        self.document['sources'][1]['execution_control']['entries'].pop('job:pulse-collab-inbox')
        row,_=self.project()
        self.assertEqual(row['title'],'协作收件箱巡检 · 3 个 Agent')
        self.assertEqual(row['progress'],'未启用：Pulse')
        self.document['sources'][1]['jobs'][0]['owner']='pulse'
        row,_=self.project()
        self.assertEqual(row['status'],'Aki 运行归属冲突')
        self.setUp();self.document['sources'][0]['status']='unavailable'
        row,_=self.project()
        self.assertEqual((row['color'],row['status']),('orange','来源待核验'))


class ContractDeliveryTests(unittest.TestCase):
    """Deliver-only contract gates on a conversation-only node fold into one row."""
    AGENTS=('pulse','steward-vultr')
    def setUp(self):
        self.document=source_document()
        oracle=self.document['sources'][2]
        oracle['execution_control']=dict(automatic_enabled=True,reason='逐项登记',decision_ref='WI422',updated_at=NOW.isoformat(),
            entries={f'job:{agent}-collab-deliver':dict(owner=agent,enabled=True) for agent in self.AGENTS})
        oracle['jobs']=[self.deliver(agent) for agent in self.AGENTS]
    def deliver(self,agent,owner=None):
        value=job(f'{agent}-collab-deliver',owner=owner or agent,delivery='none',skip_allowed=True,
                  schedule=dict(expr='0-59/10 * * * *',tz='Asia/Shanghai'))
        value['state']['lastResult'].update(startedAt='2026-09-18T04:30:01Z',finishedAt='2026-09-18T04:30:05Z',
            scheduledFor='2026-09-18T04:30:00Z',deliveryStatus='skipped',skipped=True)
        return value
    def rows(self):
        # Each node is read after its last round finished; the reader judges at that read.
        for source in self.document['sources']: source['observed_at']=(NOW+timedelta(seconds=30)).isoformat()
        return {r['id']:r for r in a.metrics(self.document,NOW+timedelta(seconds=30))[0][0]['value']}
    def test_every_agents_deliver_gate_folds_into_one_row(self):
        rows=self.rows()
        row=rows[a.DELIVER_ID]
        self.assertEqual(row['title'],'协作合同投递 · 2 个 Agent')
        self.assertEqual((row['color'],row['status']),('green','12:30 全部按时'))
        self.assertEqual(row['node'],ORACLE)
        self.assertFalse(any('collab-deliver' in key and key!=a.DELIVER_ID for key in rows))
    def test_a_gate_not_named_for_its_owner_keeps_its_own_row(self):
        self.document['sources'][1]['execution_control']=dict(automatic_enabled=True,reason='r',decision_ref='d',
            updated_at=NOW.isoformat(),entries={'job:tcloud-pulse-collab-deliver':dict(owner='pulse',enabled=True)})
        self.document['sources'][1]['jobs']=[self.deliver('tcloud-pulse',owner='pulse')]
        rows=self.rows()
        self.assertIn('job:ownermac:tcloud-pulse-collab-deliver',rows)
        self.assertEqual(rows[a.DELIVER_ID]['title'],'协作合同投递 · 2 个 Agent')
    def test_without_deliver_gates_there_is_no_row(self):
        self.document['sources'][2]['jobs']=[]
        self.assertNotIn(a.DELIVER_ID,self.rows())
    def assert_unpermitted_gate_keeps_its_notice(self):
        rows=self.rows()
        notice=rows['job:'+ORACLE+':steward-vultr-collab-deliver']
        self.assertEqual((notice['title'],notice['status'],notice['reason'],notice['expectation'],notice['category']),
            ('steward-vultr-collab-deliver','未获许可','','','inactive'))
        return rows
    def test_a_gate_without_permission_keeps_the_notice(self):
        del self.document['sources'][2]['execution_control']['entries']['job:steward-vultr-collab-deliver']
        rows=self.assert_unpermitted_gate_keeps_its_notice()
        self.assertEqual(rows[a.DELIVER_ID]['title'],'协作合同投递 · 1 个 Agent')
    def test_a_disabled_permission_keeps_the_notice(self):
        self.document['sources'][2]['execution_control']['entries']['job:steward-vultr-collab-deliver']['enabled']=False
        self.assert_unpermitted_gate_keeps_its_notice()
    def test_a_global_pause_folds_no_gate(self):
        self.document['sources'][2]['execution_control']['automatic_enabled']=False
        rows=self.rows()
        self.assertNotIn(a.DELIVER_ID,rows)
        self.assertIn('job:'+ORACLE+':pulse-collab-deliver',rows)


class ReviewDispatchTests(unittest.TestCase):
    """Permitted PR review dispatch jobs fold into one row judged by each job's own results."""
    IDS=('pulse-pr-review-codex','pulse-pr-review-cc')
    LATER=NOW+timedelta(seconds=40)
    def setUp(self):
        self.document=source_document()
        self.document['sources'][1]['execution_control']=dict(automatic_enabled=True,reason='逐项登记',
            decision_ref='WI422',updated_at=NOW.isoformat(),
            entries={f'job:{i}':dict(owner='pulse',enabled=True) for i in self.IDS})
        self.document['sources'][1]['jobs']=[self.review(i,'pulse') for i in self.IDS]
        self.jobs=self.document['sources'][1]['jobs']
    def review(self,ident,owner):
        value=job(ident,owner=owner,delivery='none',skip_allowed=True,schedule=dict(expr='* * * * *',tz='Asia/Shanghai'))
        value['state']['lastResult'].update(startedAt='2026-09-18T04:30:01Z',finishedAt='2026-09-18T04:30:31Z',
            scheduledFor='2026-09-18T04:30:00Z',deliveryStatus='skipped',skipped=True,skipSummary='PR_REVIEW_SKIP')
        return value
    def rows(self):
        for source in self.document['sources']: source['observed_at']=self.LATER.isoformat()
        return {r['reference'] if r['reference'].startswith('job:') else r['id']:r
                for r in a.metrics(self.document,self.LATER)[0][0]['value']}
    def refused(self,j):
        j['state']['lastResult'].update(skipped=True,reasonCode='automatic_paused',skipSummary=None)
        j['state']['lastResult'].pop('executionStatus',None)
    def test_rounds_the_gate_refused_are_not_folded_into_on_time(self):
        for j in self.jobs: self.refused(j)
        row=self.rows()[a.REVIEW_ID]
        self.assertEqual((row['color'],row['status'],row['attention']),('gray','2 项未获许可',True))
        self.jobs[1]['state']['lastResult'].update(skipped=True,reasonCode=None,skipSummary='PR_REVIEW_SKIP',executionStatus='ok')
        row=self.rows()[a.REVIEW_ID]
        self.assertEqual((row['color'],row['attention']),('gray',True));self.assertEqual(row['status'],'Pulse（codex） 未获许可')
        # One member still runs: the row stays in its purpose, gray for the refused one.
        self.assertEqual((row['category'],row['category_origin_title']),('coordination',''))
        self.assertNotIn('全部按时',row['status'])
    def test_every_review_job_folds_into_one_quiet_row(self):
        rows=self.rows()
        row=rows[a.REVIEW_ID]
        self.assertEqual(row['title'],'PR 异构审核派发 · 1 个 Agent')
        self.assertEqual((row['color'],row['status'],row['attention']),('green','12:30 全部按时',False))
        self.assertEqual((row['progress'],row['reason']),('',''))
        self.assertIn('不等于代码审核已完成',row['expectation'])
        self.assertEqual(row['next_at'],'2026-09-18T04:31:00+00:00')
        self.assertFalse(any('pr-review' in key and key!=a.REVIEW_ID for key in rows))
    def test_a_slot_that_comes_while_peers_are_read_is_judged_at_the_read(self):
        # Rounds run every minute for about 30 s; the snapshot is rendered seconds after the read.
        def at(read):
            for source in self.document['sources']: source['observed_at']=read.isoformat()
            return {r['id']:r for r in a.metrics(self.document,read+timedelta(seconds=9))[0][0]['value']}[a.REVIEW_ID]
        row=at(datetime(2026,9,18,4,30,55,tzinfo=timezone.utc))
        self.assertEqual((row['color'],row['status']),('green','12:30 全部按时'))
        # The next slot has come and Relay has not recorded its run yet: the round before is on time, this one starting.
        row=at(datetime(2026,9,18,4,31,3,tzinfo=timezone.utc))
        self.assertEqual((row['color'],row['status']),('green','12:30 全部按时'))
        # A slot past its start window with the round before it still the last receipt is owed.
        row=at(datetime(2026,9,18,4,32,30,tzinfo=timezone.utc))
        self.assertEqual((row['color'],row['status']),('orange','2 项本轮结果待核验'))
        # Both members failed at 12:30, then the 12:31 slot came: the row never reads on time.
        for j in self.jobs: j['state']['lastResult'].update(status='error',executionStatus='error',skipped=False,skipSummary=None)
        self.assertNotEqual(at(datetime(2026,9,18,4,31,3,tzinfo=timezone.utc))['color'],'green')
        # A first slot with no receipt at all is to be checked, not on time.
        for j in self.jobs: j['state'].pop('lastResult');j['state']['activatedAt']='2026-09-18T04:30:30Z'
        row=at(datetime(2026,9,18,4,31,3,tzinfo=timezone.utc))
        self.assertEqual((row['color'],row['status']),('orange','2 项结果待核验'))
    def test_a_read_across_the_minute_judges_receipt_and_next_slot_at_one_cut_off(self):
        # The node's state was read at 12:31:00.2; its 12:30 round finished at 12:31:00.09.
        read=datetime(2026,9,18,4,31,0,200000,tzinfo=timezone.utc)
        for j in self.jobs: j['state']['lastResult'].update(finishedAt='2026-09-18T04:31:00.090Z')
        for source in self.document['sources']: source['observed_at']=read.isoformat()
        row={r['id']:r for r in a.metrics(self.document,read+timedelta(seconds=9))[0][0]['value']}[a.REVIEW_ID]
        self.assertEqual((row['color'],row['status'],row['next_at']),('orange','执行中','2026-09-18T04:32:00+00:00'))
        # Read just before the minute, that receipt is not yet in the state the reader judges.
        early=read-timedelta(seconds=1)
        for source in self.document['sources']: source['observed_at']=early.isoformat()
        row={r['id']:r for r in a.metrics(self.document,read+timedelta(seconds=9))[0][0]['value']}[a.REVIEW_ID]
        self.assertEqual(row['next_at'],'2026-09-18T04:31:00+00:00');self.assertNotEqual(row['color'],'green')
    def at(self,read):
        for source in self.document['sources']: source['observed_at']=read.isoformat()
        return {r['id']:r for r in a.metrics(self.document,read+timedelta(seconds=9))[0][0]['value']}[a.REVIEW_ID]
    def test_members_before_their_first_slot_are_due_not_on_time(self):
        read=datetime(2026,9,18,4,30,55,tzinfo=timezone.utc)
        def unstarted(j):
            j['state'].pop('lastResult');j['state']['activatedAt']='2026-09-18T04:30:30Z'
        for j in self.jobs: unstarted(j)
        row=self.at(read)
        self.assertEqual((row['color'],row['status'],row['last_result_at'],row['next_at']),
                         ('green','未到时间',None,'2026-09-18T04:31:00+00:00'))
        self.assertNotIn('全部按时',row['status']);self.assertEqual(row['reason'],'Pulse（cc）、Pulse（codex） 启用后第一轮尚未到点')
        # One member's 12:30 round is done, the other's first slot has not come: not yet all on time.
        self.setUp();unstarted(self.jobs[1])
        row=self.at(read)
        self.assertEqual((row['color'],row['status'],row['reason']),('green','Pulse（cc） 未到时间','Pulse（cc） 启用后第一轮尚未到点'))
        self.assertEqual(row['last_result_at'],'2026-09-18T04:30:31Z')
        # A member still running outweighs one not yet due.
        self.jobs[0]['current_run_live']=True
        self.assertEqual(self.at(read)['status'],'执行中')
    def test_the_round_before_is_the_plan_slot_right_before_the_due_one(self):
        # The 12:30 receipt is the last; nothing was claimed or recorded for 12:31.
        for second in (0,0.5,30):
            read=datetime(2026,9,18,4,32,tzinfo=timezone.utc)+timedelta(seconds=second)
            row=self.at(read)
            self.assertEqual((row['color'],row['status']),('orange','2 项本轮结果待核验'),second)
            self.assertIn('09-18 12:30',row['reason'])
        # At the first instant of 12:31 the 12:30 receipt is the round right before: on time, starting.
        self.assertEqual(self.at(datetime(2026,9,18,4,31,tzinfo=timezone.utc))['status'],'12:30 全部按时')
        # A plan with a gap between slots: the slot before 12:40 is 12:20, not 12:39.
        for j in self.jobs: j['schedule']=dict(expr='*/20 * * * *',tz='Asia/Shanghai');j['state']['lastResult'].update(
            scheduledFor='2026-09-18T04:20:00Z',startedAt='2026-09-18T04:20:01Z',finishedAt='2026-09-18T04:20:31Z')
        slot=datetime(2026,9,18,4,40,tzinfo=timezone.utc)
        self.assertEqual(self.at(slot+timedelta(seconds=30))['status'],'12:20 全部按时')
        for j in self.jobs: j['state']['lastResult'].update(
            scheduledFor='2026-09-18T04:00:00Z',startedAt='2026-09-18T04:00:01Z',finishedAt='2026-09-18T04:00:31Z')
        self.assertEqual(self.at(slot+timedelta(seconds=30))['status'],'2 项本轮结果待核验')
    def live(self,j,slot='2026-09-18T04:31:00Z',phase='running'):
        j['current_run_live']=True
        j['state']['currentRun']=dict(definitionHash=HASH,phase=phase,startedAt=slot.replace(':00Z',':00.040Z'),scheduledFor=slot)
    def test_a_live_round_after_an_on_time_round_is_on_time(self):
        # Every minute, about 30 s a round: read at 12:31:20 while the 12:31 round runs; the 12:30 round is done.
        read=datetime(2026,9,18,4,31,20,tzinfo=timezone.utc)
        for j in self.jobs: self.live(j)
        row=self.at(read)
        self.assertEqual((row['color'],row['status'],row['reason'],row['attention']),('green','12:30 全部按时','',False))
        self.assertEqual(a.stage(dict(self.jobs[0],observed_at=read.isoformat()),read)[:2],('green',a.ON_TIME_RUNNING))
        self.live(self.jobs[0],phase='queued')
        self.assertEqual(a.stage(dict(self.jobs[0],observed_at=read.isoformat()),read)[:2],('green',a.ON_TIME_QUEUED))
        # The round before has no receipt of its own: in progress, not on time.
        for j in self.jobs: j['state']['lastResult'].update(scheduledFor='2026-09-18T04:29:00Z')
        row=self.at(read)
        self.assertEqual((row['color'],row['status']),('orange','执行中'))
        self.assertEqual(row['reason'],'Pulse（cc）、Pulse（codex） 本轮尚无回执')
    def test_a_live_round_is_on_time_only_after_a_green_round_and_within_its_slot(self):
        read=datetime(2026,9,18,4,31,20,tzinfo=timezone.utc)
        def status(change):
            self.setUp()
            for j in self.jobs: self.live(j)
            change(self.jobs[0])
            row=self.at(read)
            return row['color'],row['status']
        def failed(j): j['state']['lastResult'].update(status='error',executionStatus='error',skipped=False,skipSummary=None)
        def ended_late(j): j['state']['lastResult'].update(finishedAt='2026-09-18T04:31:05Z')
        def earlier_slot(j):
            # The 12:30 run is still going at 12:31: past its window, so the 12:31 round is not on time.
            j['state']['lastResult'].update(scheduledFor='2026-09-18T04:29:00Z',startedAt='2026-09-18T04:29:00Z',finishedAt='2026-09-18T04:29:30Z')
            self.live(j,slot='2026-09-18T04:30:00Z')
        def unverified(j): j['state']['lastResult'].update(skipped=False,skipSummary=None,executionStatus=None)
        for name,change in (('failed',failed),('ended after the slot',ended_late),('earlier slot',earlier_slot),
                            ('without a clear result',unverified)):
            self.assertEqual(status(change),('orange','执行中'),name)
    def test_an_event_receipt_between_two_slots_is_no_rounds_evidence(self):
        # Every 20 min; 12:20 was never claimed; an event run recorded its own minute, 12:33.
        for j in self.jobs: j['schedule']=dict(expr='*/20 * * * *',tz='Asia/Shanghai');j['state']['lastResult'].update(
            scheduledFor='2026-09-18T04:33:00Z',startedAt='2026-09-18T04:33:01Z',finishedAt='2026-09-18T04:33:31Z')
        read=datetime(2026,9,18,4,40,15,tzinfo=timezone.utc)
        row=self.at(read)
        self.assertEqual((row['color'],row['status'],row['attention']),('orange','2 项本轮结果待核验',True))
        self.assertIn('09-18 12:33',row['reason'])
        # Same for a single row: no start is presumed from a receipt outside the plan.
        j=deepcopy(self.jobs[0]);j.update(delivery='feishu_document',skip_allowed=False)
        j['state']['lastResult'].update(skipped=False,skipSummary=None,deliveryStatus='sent')
        self.assertEqual(a.stage(dict(j,observed_at=read.isoformat()),read)[1],'本轮结果待核验')
        # A manual run records no slot at all.
        for j in self.jobs: j['state']['lastResult'].pop('scheduledFor')
        self.assertEqual(self.at(read)['status'],'2 项本轮结果待核验')
        # A receipt names no trigger source: an event run in the 12:20 minute is that slot's round.
        for j in self.jobs: j['state']['lastResult'].update(
            scheduledFor='2026-09-18T04:20:00Z',startedAt='2026-09-18T04:20:40Z',finishedAt='2026-09-18T04:21:10Z')
        self.assertEqual(self.at(read)['status'],'12:21 全部按时')
        # Past the start window it is owed all the same.
        self.assertEqual(self.at(read+a.START_WINDOW)['status'],'2 项本轮结果待核验')
    def test_detail_names_only_failed_or_unverified_review_jobs(self):
        self.jobs[0]['state']['lastResult'].update(status='error',executionStatus='error',skipped=False,skipSummary=None)
        self.jobs[1]['current_run_live']=True
        row=self.rows()[a.REVIEW_ID]
        self.assertEqual((row['color'],row['status'],row['attention']),('red','Pulse（codex） 执行失败',True))
        self.assertEqual(row['progress'],'Pulse（codex） · ownermac · 执行失败')
        self.jobs[0]['state']['lastResult'].update(status='ok',executionStatus='ok',skipped=True,skipSummary='PR_REVIEW_SKIP')
        self.jobs[1]['current_run_live']=False;self.jobs[1]['definition_verified']=False
        row=self.rows()[a.REVIEW_ID]
        self.assertEqual((row['color'],row['status']),('orange','Pulse（cc） 配置待核验'))
    def test_a_dispatched_round_is_not_a_completed_code_review(self):
        self.jobs[0]['state']['lastResult'].update(skipped=False,skipSummary=None)
        row=self.rows()[a.REVIEW_ID]
        self.assertEqual(row['color'],'green');self.assertIn('全部按时',row['status'])
        self.assertIn('派发成功不等于代码审核已完成',row['expectation'])
        self.assertNotIn('审核已完成',row['status']+row['reason'])
    def test_every_agents_review_pair_counts_once_per_agent(self):
        control=self.document['sources'][1]['execution_control']['entries']
        for owner,ident in (('hestia','hestia-pr-review-cc'),('hestia','hestia-pr-review-codex'),('pulse','vigil-pr-review-cc')):
            control['job:'+ident]=dict(owner=owner,enabled=True)
            self.jobs.append(self.review(ident,owner))
        rows=self.rows()
        self.assertEqual(rows[a.REVIEW_ID]['title'],'PR 异构审核派发 · 2 个 Agent')
        # A review job owned by another Agent is not that Agent's review pair; it stays its own row.
        self.assertEqual(rows['job:vigil-pr-review-cc']['title'],'vigil-pr-review-cc')
        self.assertNotIn('vigil-pr-review-cc',rows[a.REVIEW_ID]['reference'])
    def test_unpermitted_review_jobs_keep_the_permission_notice(self):
        self.document['sources'][1]['execution_control']['entries']['job:pulse-pr-review-cc']['enabled']=False
        self.jobs.append(job('pulse-unregistered-entry',owner='pulse'))
        rows=self.rows()
        self.assertEqual(rows[a.REVIEW_ID]['reference'],'pulse-pr-review-codex')
        for reference in ('job:pulse-pr-review-cc','job:pulse-unregistered-entry'):
            self.assertEqual(rows[reference]['title'],reference[4:])
            self.assertEqual((rows[reference]['reason'],rows[reference]['expectation']),('',''))
            self.assertEqual((rows[reference]['color'],rows[reference]['status']),('gray','未获许可'))
        self.document['sources'][1]['execution_control']['entries']['job:pulse-pr-review-codex']['enabled']=False
        self.assertNotIn(a.REVIEW_ID,self.rows())


class UncataloguedJobTests(unittest.TestCase):
    """A permitted job without a service row shows its own name; a disabled one is omitted."""
    def setUp(self):
        self.document=source_document()
        self.document['sources'][1]['execution_control']=dict(automatic_enabled=True,reason='逐项登记',
            decision_ref='WI422',updated_at=NOW.isoformat(),
            entries={'job:hestia-heartbeat':dict(owner='hestia',enabled=True,decision_ref='WI418')})
        self.document['sources'][1]['jobs']=[job('hestia-heartbeat',owner='hestia',name='Hestia 心跳',delivery='none'),
                                             job('hestia-retired',owner='hestia',enabled=False)]
    def rows(self):
        return {r['reference']:r for r in a.metrics(self.document,NOW)[0][0]['value'] if r['reference'].startswith('job:')}
    def test_permitted_job_is_named_and_judged_by_its_own_result(self):
        row=self.rows()['job:hestia-heartbeat']
        self.assertEqual((row['title'],row['owner'],row['decision_ref']),('Hestia 心跳','hestia','WI418'))
        self.assertEqual((row['color'],row['status']),('green','已执行 · 未核验'))
        # The standing gap is the row's own reason; no expectation is invented.
        self.assertEqual((row['reason'],row['expectation'],row['progress']),('未配业务结果检查，只能确认程序跑完','',''))
        self.document['sources'][1]['jobs'][0].pop('name')
        self.assertEqual(self.rows()['job:hestia-heartbeat']['title'],'hestia-heartbeat')
    def test_disabled_job_without_a_service_row_is_omitted(self):
        self.assertNotIn('job:hestia-retired',self.rows())


class SiteReaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.home=Path(self.tmp.name);self.root=self.home/'.local/share/pulse'
        (self.root/'config/relay').mkdir(parents=True);(self.root/'data/relay').mkdir(parents=True)
        self.config=self.root/'config/relay/cron-jobs.json';self.state=self.root/'data/relay/cron-jobs-state.json'
        self.map=self.root/'config/relay/paths.json'
        self.map.write_text(json.dumps(dict(schema='pulse_relay_paths/v1',site='tcloud',root=str(self.root),paths=dict(cronConfig=str(self.config),cronState=str(self.state)))))
        self.config.write_text(json.dumps(dict(version=2,jobs=[])))
        self.state.write_text(json.dumps(dict(version=1,jobs={})))
    def read(self):return read_site(self.home,'tcloud',NOW.isoformat())
    def test_empty_configuration_is_known_empty_not_missing(self):
        self.assertEqual(self.read()['status'],'available');self.assertEqual(self.read()['jobs'],[])
        self.config.unlink();self.assertEqual(self.read()['status'],'unavailable')
    def test_the_observation_is_stamped_when_the_scheduler_state_is_read(self):
        before=datetime.now(timezone.utc)
        value=read_site(self.home,'tcloud',NOW.isoformat())
        # Not the caller's earlier instant: every receipt in the state finished before this cut-off.
        self.assertGreaterEqual(a.date(value['observed_at']),before)
        self.config.unlink()
        self.assertEqual(read_site(self.home,'tcloud',NOW.isoformat())['observed_at'],NOW.isoformat())
    def test_inventory_never_exports_prompt_or_secrets(self):
        private=dict(id='not-a-selected-job',enabled=True,owner='hestia',schedule=dict(expr='*/5 * * * *',tz='Asia/Shanghai'),prompt='private-needle')
        selected=dict(id='aki-19e4fb47ffb',enabled=False,owner='aki',schedule=dict(expr='0 12 * * *',tz='Asia/Shanghai'),agent=dict(prompt='private-needle',workspace='/private/workspace'),delivery=dict(mode='none',token='private-needle'))
        self.config.write_text(json.dumps(dict(version=2,jobs=[private,selected])))
        value=self.read();self.assertEqual(value['status'],'available');self.assertEqual(len(value['jobs']),2)
        self.assertNotIn('private-needle',json.dumps(value));self.assertNotIn('/private/workspace',json.dumps(value))
    def test_reader_exports_a_job_name_only_when_one_is_set(self):
        named=dict(id='hestia-heartbeat',enabled=True,owner='hestia',name='Hestia 心跳',schedule=dict(expr='30 7 * * 1',tz='Asia/Shanghai'))
        bare=dict(id='hestia-other',enabled=True,owner='hestia',name=' ',schedule=dict(expr='30 7 * * 1',tz='Asia/Shanghai'))
        self.config.write_text(json.dumps(dict(version=2,jobs=[named,bare])))
        jobs={j['id']:j for j in self.read()['jobs']}
        self.assertEqual(jobs['hestia-heartbeat']['name'],'Hestia 心跳');self.assertNotIn('name',jobs['hestia-other'])
    def test_reader_exports_a_one_time_schedule_and_unknown_plans_only_affect_their_row(self):
        once=dict(id='ken-remind',enabled=True,owner='ken',schedule=dict(at='2026-11-25T00:30:00.000Z',tz='Asia/Shanghai',note='x'))
        self.config.write_text(json.dumps(dict(version=2,jobs=[once])))
        self.state.write_text(json.dumps(dict(version=1,jobs={'ken-remind':dict(onceFiredFor='2026-11-25T00:30:00.000Z',
            lastResult=dict(runId='r',status='ok',scheduledFor='2026-11-25T00:30:00.000Z',trigger='cron'))})))
        read=self.read()['jobs'][0]
        self.assertEqual(read['schedule'],dict(at='2026-11-25T00:30:00.000Z',tz='Asia/Shanghai'))
        self.assertEqual(read['state']['onceFiredFor'],'2026-11-25T00:30:00.000Z')
        self.assertEqual(read['state']['lastResult']['trigger'],'cron')
        # A state written before Relay recorded the claim or the trigger exports them as unknown.
        self.state.write_text(json.dumps(dict(version=1,jobs={'ken-remind':dict(lastResult=dict(runId='r',status='ok'))})))
        read=self.read()['jobs'][0]
        self.assertIsNone(read['state']['onceFiredFor']);self.assertIsNone(read['state']['lastResult']['trigger'])
        # A plan this reader does not know (both kinds, an `at` without `tz`, not an object) is that row's
        # unknown plan; the node and its other jobs stay readable. A zone ZoneInfo lacks is the row's too.
        odd=[dict(once,id='ken-both',schedule=dict(at=once['schedule']['at'],expr='30 8 25 11 *',tz='Asia/Shanghai')),
             dict(once,id='ken-no-tz',schedule=dict(at=once['schedule']['at'])),
             dict(once,id='ken-text',schedule='30 8 25 11 *'),
             dict(once,id='ken-offset',schedule=dict(at=once['schedule']['at'],tz='+08:00')),
             dict(once,id='ken-pst',schedule=dict(at=once['schedule']['at'],tz='PST')),
             dict(once,id='ken-lower',schedule=dict(at=once['schedule']['at'],tz='us/eastern'))]
        self.config.write_text(json.dumps(dict(version=2,jobs=[once,*odd])))
        report=self.read()
        self.assertEqual(report['status'],'available')
        read={j['id']:j for j in report['jobs']}
        self.assertEqual({k:read[k]['schedule'] for k in ('ken-both','ken-no-tz','ken-text')},{'ken-both':None,'ken-no-tz':None,'ken-text':None})
        self.assertEqual(read['ken-remind']['schedule'],dict(at='2026-11-25T00:30:00.000Z',tz='Asia/Shanghai'))
        from pulse_stats.automation_layout import describe
        self.assertEqual({k:describe(read[k]['schedule']) for k in read},
            {'ken-remind':('一次 11-25','08:30'),'ken-both':('计划未知',''),'ken-no-tz':('计划未知',''),
             'ken-text':('计划未知',''),'ken-offset':('计划未知',''),'ken-pst':('计划未知',''),'ken-lower':('计划未知','')})
        # A zone this reader refuses leaves the moment unjudged too: Relay loads no such job.
        for name in ('ken-both','ken-text','ken-offset','ken-pst','ken-lower'):
            self.assertEqual(a._safe_stage(dict(read[name],definition_verified=True),NOW)[:2],('orange','结果待核验'),name)
    def test_relay_receipts_of_a_one_time_round_reach_its_row_through_the_reader(self):
        """Receipts in the shape Relay's finishObservation persists, read by read_site, judged by stage."""
        at='2026-09-18T04:00:00.000Z'
        def relay(run_id,**result):
            return dict(definitionHash=HASH,phase='running',startedAt='2026-09-18T04:00:00.010Z',scheduledFor=at,trigger='cron',
                schedulerPid=4242,schedulerStartedAt=1758160000000,runId=run_id,finishedAt='2026-09-18T04:00:02.000Z',
                status='ok',executionStatus='ok',deferred=False,**{'skipped':False,**result})
        receipts={'ken-once-ran':relay('r1',deliveryStatus='skipped'),
            'ken-once-woke':relay('r2',deliveryStatus='skipped',skipped=True,reasonCode='wake_delivered'),
            'ken-once-unsent':relay('r3',deliveryStatus='sent',skipped=True,reasonCode='wake_not_delivered'),
            'ken-once-paused':relay('r4',deliveryStatus='skipped',skipped=True,reasonCode='automatic_paused')}
        self.config.write_text(json.dumps(dict(version=2,jobs=[dict(id=name,enabled=True,owner='ken',schedule=dict(at=at,tz='Asia/Shanghai'),
            delivery=dict(mode='none'),**({'agent':dict(gate=dict(command='/g'))} if name!='ken-once-ran' else {})) for name in receipts])))
        self.state.write_text(json.dumps(dict(version=1,jobs={name:dict(consecutiveErrors=0,definitionHash=HASH,activatedAt='2026-09-18T00:00:00.000Z',
            onceFiredFor=at,lastResult=receipt) for name,receipt in receipts.items()})))
        read={j['id']:dict(j,definition_verified=True) for j in self.read()['jobs']}
        self.assertEqual(read['ken-once-unsent']['state']['lastResult']['reasonCode'],'wake_not_delivered')
        self.assertEqual({name:a._safe_stage(j,NOW)[:2] for name,j in read.items()},
            {'ken-once-ran':('green','已执行 · 未核验'),'ken-once-woke':('green','已唤醒'),
             'ken-once-unsent':('orange','未送达'),'ken-once-paused':('gray','未获许可')})
    def test_a_one_time_round_in_flight_shows_its_phase_through_the_reader(self):
        """The same current_run_live as a cron job: a live scheduler's run is queued or running; a gone one's is not."""
        at='2026-09-18T04:00:00.000Z'
        lstart=subprocess.run(['/bin/ps','-p',str(os.getpid()),'-o','lstart='],capture_output=True,text=True,
                              env={**os.environ,'LC_ALL':'C'}).stdout.strip()
        started=datetime.strptime(lstart,'%a %b %d %H:%M:%S %Y').astimezone().timestamp()*1000
        def run(**fields):
            return dict(dict(definitionHash=HASH,phase='running',startedAt='2026-09-18T04:00:00.010Z',scheduledFor=at,trigger='cron',
                             schedulerPid=os.getpid(),schedulerStartedAt=started),**fields)
        base=dict(consecutiveErrors=0,definitionHash=HASH,activatedAt='2026-09-18T00:00:00.000Z',onceFiredFor=at)
        states={'ken-once-running':dict(base,currentRun=run()),'ken-once-queued':dict(base,currentRun=run(phase='queued')),
                # A run recorded by a scheduler process that is gone is not in flight: claimed, no result.
                'ken-once-dead':dict(base,currentRun=run(schedulerStartedAt=started-60_000))}
        self.config.write_text(json.dumps(dict(version=2,jobs=[dict(id=name,enabled=True,owner='ken',schedule=dict(at=at,tz='Asia/Shanghai'),
            delivery=dict(mode='none')) for name in states])))
        self.state.write_text(json.dumps(dict(version=1,jobs=states)))
        read={j['id']:dict(j,definition_verified=True) for j in self.read()['jobs']}
        self.assertEqual({n:j['current_run_live'] for n,j in read.items()},
                         {'ken-once-running':True,'ken-once-queued':True,'ken-once-dead':False})
        self.assertEqual({n:a._safe_stage(j,NOW)[:2] for n,j in read.items()},
            {'ken-once-running':('orange','执行中'),'ken-once-queued':('orange','排队中'),'ken-once-dead':('orange','结果待核验')})
    def test_beside_an_old_run_still_running_a_one_time_row_waits_and_owes_nothing_through_the_reader(self):
        """Concurrency 2: the old moment's run still runs while the new moment hit the subscription limit.

        Read by read_site with the real definition fingerprint and a live scheduler process, projected by
        metrics: the row waits for its retry, and that deferred receipt is not also owed; the old definition's
        unsettled round stays in history.
        """
        node=host_node()
        if node is None:self.skipTest('no Node on this host')
        at,old_at='2026-09-18T04:00:00.000Z','2026-09-18T02:00:00.000Z'
        definition=dict(id='ken-once',name='提醒',enabled=True,owner='ken',maxConcurrent=2,schedule=dict(at=at,tz='Asia/Shanghai'),
            agent=dict(workspace='/ws/ken',prompt='p'),delivery=dict(mode='none'))
        digest=hashlib.sha256(json.dumps(definition,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()
        lstart=subprocess.run(['/bin/ps','-p',str(os.getpid()),'-o','lstart='],capture_output=True,text=True,
                              env={**os.environ,'LC_ALL':'C'}).stdout.strip()
        process=dict(schedulerPid=os.getpid(),schedulerStartedAt=datetime.strptime(lstart,'%a %b %d %H:%M:%S %Y').astimezone().timestamp()*1000)
        old_run=dict(runId='run-old',definitionHash='b'*64,trigger='cron',scheduledFor=old_at,startedAt='2026-09-18T02:00:01Z',
                     phase='running',**process)
        deferred=dict(runId='run-limit',definitionHash=digest,trigger='cron',scheduledFor=at,startedAt='2026-09-18T04:00:01Z',
                      finishedAt='2026-09-18T04:01:00Z',status='error',executionStatus='error',deliveryStatus='skipped',
                      deferred=True,phase='running',**process)
        old_failed=dict(deferred,runId='run-old-failed',definitionHash='b'*64,scheduledFor='2026-09-17T02:00:00.000Z',
                        startedAt='2026-09-17T02:00:01Z',finishedAt='2026-09-17T02:05:00Z',deferred=False)
        self.config.write_text(json.dumps(dict(version=2,jobs=[definition])))
        self.state.write_text(json.dumps(dict(version=1,jobs={'ken-once':dict(consecutiveErrors=0,definitionHash=digest,
            activatedAt='2026-09-18T03:00:00.000Z',onceFiredFor=at,currentRun=old_run,lastResult=deferred,
            unresolvedResults=[old_failed,deferred],quotaRetries=[dict(scheduledFor=at,attempts=1)])})))
        with patch.object(automation_source,'definition_node',lambda site:node):
            read=self.read()['jobs'][0]
        self.assertEqual((read['definition_verified'],read['current_run_live']),(True,True))
        d=source_document()
        d['sources'][1]['execution_control']=dict(automatic_enabled=True,reason='r',decision_ref='d',updated_at=NOW.isoformat(),
            entries={'job:ken-once':dict(owner='ken',enabled=True)})
        d['sources'][1]['jobs']=[read]
        row=next(r for r in a.metrics(d,NOW)[0][0]['value'] if r['id']=='job:ownermac:ken-once')
        self.assertEqual((row['color'],row['status']),('orange','等待重试'))
        self.assertIn('另有一次运行仍在进行，不属本轮',row['reason'])
        self.assertEqual(row['history'],'ownermac · ken-once · 旧定义未核销 1 轮（09-17 10:00 执行失败）')
    def test_a_gate_skip_summary_reaches_the_checkout_row_through_the_reader(self):
        job=dict(id='pulse-four-end-sync',enabled=True,owner='pulse',schedule=dict(expr='*/30 * * * *',tz='Asia/Shanghai'))
        self.config.write_text(json.dumps(dict(version=2,jobs=[job])))
        result=dict(runId='r',skipped=True,status='ok',skipSummary='owner/repo blocked (already reported): main diverged')
        self.state.write_text(json.dumps(dict(version=1,jobs={'pulse-four-end-sync':dict(lastResult=result)})))
        read=next(j for j in self.read()['jobs'] if j['id']=='pulse-four-end-sync')
        self.assertEqual(read['state']['lastResult']['skipSummary'],result['skipSummary'])
    def test_reader_names_a_configured_verify_and_keeps_its_receipt(self):
        job=dict(id='aki-19e4fb47ffb',enabled=True,owner='aki',schedule=dict(expr='0 12 * * *',tz='Asia/Shanghai'),
                 agent=dict(verify=dict(command='/fake/record-check',args=['daily'])))
        plain=dict(id='aki-19dad28dcce',enabled=True,owner='aki',schedule=dict(expr='0 12 * * *',tz='Asia/Shanghai'))
        self.config.write_text(json.dumps(dict(version=2,jobs=[job,plain])))
        self.state.write_text(json.dumps(dict(version=1,jobs={'aki-19e4fb47ffb':dict(lastResult=dict(runId='r',status='ok',verifyStatus='passed'))})))
        read={j['id']:j for j in self.read()['jobs']}
        self.assertTrue(read['aki-19e4fb47ffb']['requires_verify']);self.assertFalse(read['aki-19dad28dcce']['requires_verify'])
        self.assertEqual(read['aki-19e4fb47ffb']['state']['lastResult']['verifyStatus'],'passed')
        self.assertNotIn('/fake/record-check',json.dumps(read))
    def test_missing_map_invalid_schema_duplicate_jobs_and_path_escape(self):
        self.map.unlink();self.assertEqual(self.read()['status'],'unavailable')
    def test_undeclared_cron_state_follows_the_schedulers_data_dir(self):
        # Oracle's map declares dataDir only; Relay then keeps state in dataDir/cron-jobs-state.json.
        selected=dict(id='aki-19e4fb47ffb',enabled=False,owner='aki',schedule=dict(expr='0 12 * * *',tz='Asia/Shanghai'))
        self.config.write_text(json.dumps(dict(version=2,jobs=[selected])))
        self.state.write_text(json.dumps(dict(version=1,jobs={'aki-19e4fb47ffb':dict(lastStatus='ok')})))
        self.map.write_text(json.dumps(dict(schema='pulse_relay_paths/v1',site=ORACLE,root=str(self.root),
            paths=dict(cronConfig=str(self.config),dataDir=str(self.root/'data/relay')))))
        value=read_site(self.home,ORACLE,NOW.isoformat())
        self.assertEqual(value['status'],'available')
        self.assertEqual(value['jobs'][0]['state']['lastStatus'],'ok')
        self.map.write_text(json.dumps(dict(schema='pulse_relay_paths/v1',site=ORACLE,root=str(self.root),
            paths=dict(cronConfig=str(self.config),dataDir=str(self.home/'elsewhere')))))
        self.assertEqual(read_site(self.home,ORACLE,NOW.isoformat())['status'],'unavailable')
    def test_symlink_outside_registered_root_is_not_read(self):
        outside=self.home/'outside.json';outside.write_text('{"version":2,"jobs":[]}')
        self.config.unlink();self.config.symlink_to(outside)
        self.assertEqual(self.read()['status'],'unavailable')

# Captured from ownermac's four-end-sync receipt on 11-25: Git's own words, Chinese locale, the flat reason
# every version writes. VIGIL_ROOT adds the structured list the script now writes beside it.
VIGIL_UNTRACKED=('git merge: 错误：工作区中下列未跟踪的文件将会因为合并操作而被覆盖： | '
    'PARA/Areas/happiness-cornerstone/live-well/vigil-space/memory/2026-11/23.md | 请在合并前移动或删除。 | 正在中止')
VIGIL_ROOT=dict(reason=VIGIL_UNTRACKED,blocked_paths=[
    dict(path='PARA/Areas/happiness-cornerstone/live-well/vigil-space/memory/2026-11/23.md',kind='untracked')])
WORKSPACES={'PARA/Areas/happiness-cornerstone/live-well/vigil-space/':'vigil','PARA/aki-space/':'aki',
            'Bigbird/PULSE/pulse-space/':'pulse'}
RUN='0459e8a9-3a58-4e09-ac89-043893998945'
VIGIL='PARA/Areas/happiness-cornerstone/live-well/vigil-space/memory/23.md'
# File names no reading of Git's messages can bound: a line separator, a newline, the flat separator, a header.
ODD_NAMES=('PARA/aki-space/agenda\N{LINE SEPARATOR}feedback.md','PARA/aki-space/agenda\nfeedback.md',
           'PARA/aki-space/agenda | feedback.md',
           'PARA/aki-space/error: The following untracked working tree files would be overwritten by merge:')


def blocked(tracked=(),untracked=(),**extra):
    """A refused root as converge.py writes it: its paths in `blocked_paths`, Git's words only in `reason`."""
    return dict(reason='git merge: error: …',blocked_paths=[
        *(dict(path=p,kind='tracked') for p in tracked),*(dict(path=p,kind='untracked') for p in untracked)],**extra)


class CheckoutBlockerTests(unittest.TestCase):
    """A failed shared-checkout round names the node, repository and whose change blocks it, when proven its own."""
    def setUp(self):
        self.document=source_document();self.document['agent_workspaces']=dict(WORKSPACES)
        self.site=self.document['sources'][1];self.assertEqual(self.site['site'],'ownermac')
        self.sync=job('pulse-four-end-sync',owner='pulse',delivery='none',skip_allowed=True,convergent=True,
                      schedule=dict(expr='17,47 * * * *',tz='Asia/Shanghai'))
        self.sync['state']['lastResult'].update(runId=RUN,scheduledFor='2026-09-18T04:17:00Z',startedAt='2026-09-18T04:17:00Z',
            finishedAt='2026-09-18T04:20:00Z',status='error',executionStatus='error')
        self.site['jobs']=[self.sync]
        self.receipt(VIGIL_ROOT)
    def receipt(self,root,site=None,run=RUN,status='blocked',repository='bigbird-online/CollaborateWithAI'):
        value=dict(status='available',observed_at='2026-09-18T04:19:30+00:00',roots=[
            dict(root,repository=repository,status=status),dict(repository='bigbird-online/PULSE',status='current')])
        if run is not None: value['relay_run_id']=run
        (site or self.site)['checkout_sync']=value
    def row(self):
        return next(r for r in a.metrics(self.document,NOW)[0][0]['value'] if r['id']=='checkout-follow')
    def test_a_failed_round_names_the_blocking_agent_and_path(self):
        row=self.row()
        self.assertEqual((row['color'],row['status']),('red','执行失败'))
        self.assertEqual(row['reason'],'ownermac · CollaborateWithAI：Vigil 工作区的未提交文件与 main 冲突（vigil-space/memory/2026-11/23.md）。')
    def test_each_kind_of_change_names_its_agent(self):
        self.receipt(blocked(tracked=['PARA/aki-space/notes.md'],untracked=[VIGIL]))
        self.assertEqual(self.row()['reason'],'ownermac · CollaborateWithAI：Aki 工作区的未提交修改与 main 冲突（aki-space/notes.md），'
                         'Vigil 工作区的未提交文件与 main 冲突（vigil-space/memory/23.md）。')
    def test_every_name_is_shown_whole_on_one_line(self):
        # The path is the list's own string: separators and header words stay in it; line breaks are shown escaped.
        shown=('aki-space/agenda'+chr(92)+'u2028feedback.md','aki-space/agenda'+chr(92)+'nfeedback.md',
               'aki-space/agenda | feedback.md',
               'aki-space/error: The following untracked working tree files would be overwritten by merge:')
        for name,text in zip(ODD_NAMES,shown):
            self.receipt(blocked(untracked=[name]))
            self.assertEqual(self.row()['reason'],f'ownermac · CollaborateWithAI：Aki 工作区的未提交文件与 main 冲突（{text}）。',name)
        # A name that is not UTF-8 arrives with U+FFFD for its bad bytes; it is shown so and still placed by its prefix.
        self.receipt(blocked(untracked=['PARA/aki-space/\N{REPLACEMENT CHARACTER}.md']))
        self.assertEqual(self.row()['reason'],'ownermac · CollaborateWithAI：Aki 工作区的未提交文件与 main 冲突（aki-space/\N{REPLACEMENT CHARACTER}.md）。')
    def test_a_path_in_another_repository_is_placed_under_the_coevolution_root(self):
        self.receipt(blocked(tracked=['memo/x.md','pulse-space/MEMORY.md']),repository='bigbird-online/PULSE')
        self.assertEqual(self.row()['reason'],'ownermac · PULSE：未登记的改动与 main 冲突（memo/x.md），'
                         'Pulse 工作区的未提交修改与 main 冲突（pulse-space/MEMORY.md）。')
    def test_a_cut_list_shows_its_first_paths_and_says_so(self):
        self.receipt(blocked(untracked=[f'PARA/aki-space/f{n:02d}.md' for n in range(5)],blocked_paths_truncated=True))
        self.assertEqual(self.row()['reason'],'ownermac · CollaborateWithAI：Aki 工作区的未提交文件与 main 冲突'
                         '（aki-space/f00.md、aki-space/f01.md、aki-space/f02.md 等）（路径清单被截断，可能还有其它挡路改动）。')
    def test_a_receipt_without_the_list_names_nobody(self):
        # An older script's receipt: Git's words, whatever they seem to say, are not read for paths or owners.
        old='ownermac · CollaborateWithAI：挡路原因待核验：回执没有结构化的挡路路径，无法确认是哪些文件、归谁。'
        for root in (dict(reason=VIGIL_UNTRACKED),
                     dict(reason='git merge: error: The following untracked working tree files would be overwritten by merge: | '
                                 'PARA/aki-space/agenda | feedback.md | Please move or remove them before you merge. | Aborting'),
                     dict(reason=VIGIL_UNTRACKED,reason_lines=['\t'+VIGIL]),
                     dict(reason=VIGIL_UNTRACKED,blocked_paths=[]),
                     dict(reason=VIGIL_UNTRACKED,blocked_paths=[dict(path=VIGIL,kind='other')])):
            self.receipt(root)
            self.assertEqual(self.row()['reason'],old,root)
    def test_the_convergence_scripts_own_reasons_and_failures_are_named(self):
        for reason,text in (('local main and GitHub main have diverged','本地 main 与 GitHub main 分叉'),
                            ('local main has commits that are not on GitHub','本地 main 有未推送到 GitHub 的提交'),
                            ('checkout is on feature, not main','检出在 feature 分支，不在 main'),
                            ('fetch failed: exit 128','拉取 GitHub main 失败'),
                            ('git rev-parse: odd','挡路原因待核验：回执没有结构化的挡路路径，无法确认是哪些文件、归谁')):
            self.receipt(dict(reason=reason))
            self.assertEqual(self.row()['reason'],f'ownermac · CollaborateWithAI：{text}。',reason)
        self.receipt(dict(reason='TimeoutExpired: git merge'),status='failed')
        self.assertEqual(self.row()['reason'],'ownermac · CollaborateWithAI：同步出错（TimeoutExpired: git merge）。')
    def test_an_unregistered_or_unreadable_owner_is_said_with_the_path(self):
        self.document['agent_workspaces']={}
        self.assertEqual(self.row()['reason'],'ownermac · CollaborateWithAI：未登记的改动与 main 冲突'
                         '（PARA/Areas/happiness-cornerstone/live-well/vigil-space/memory/2026-11/23.md）。')
        self.document.pop('agent_workspaces')
        self.assertIn('归属不可读的改动与 main 冲突',self.row()['reason'])
    def test_a_manual_or_other_rounds_receipt_is_not_this_rounds(self):
        # The manual entry writes the same file during the round, without the round's run id.
        unbound='挡路原因待核验：ownermac 最近的同步回执不带该轮运行号，不能确认属于该轮。'
        for run in (None,'another-run'):
            self.receipt(VIGIL_ROOT,run=run)
            row=self.row()
            self.assertEqual((row['color'],row['status'],row['reason']),('red','执行失败',unbound),run)
        # This round's own receipt is named; a node holding a manual run's receipt is to be checked, not named.
        tcloud=self.document['sources'][0]
        self.receipt(VIGIL_ROOT)
        self.receipt(dict(reason='local main and GitHub main have diverged'),site=tcloud,run=None)
        reason=self.row()['reason']
        self.assertEqual(reason,'ownermac · CollaborateWithAI：Vigil 工作区的未提交文件与 main 冲突（vigil-space/memory/2026-11/23.md）；'
                         '挡路原因待核验：tcloud 最近的同步回执不带该轮运行号，不能确认属于该轮。')
        self.assertNotIn('分叉',reason)
        tcloud['checkout_sync']=dict(status='unavailable')
        self.assertTrue(self.row()['reason'].endswith('；tcloud 的同步回执不可读。'))
        # A round without a run id of its own binds nothing.
        self.sync['state']['lastResult'].pop('runId')
        self.assertEqual(a.sync_blockers({'ownermac':self.site},self.sync['state']['lastResult'],WORKSPACES),
                         ['挡路原因待核验：ownermac 最近的同步回执不带该轮运行号，不能确认属于该轮'])
    def test_an_older_reader_without_the_receipt_shows_as_before(self):
        self.site.pop('checkout_sync')
        self.assertEqual((self.row()['color'],self.row()['status'],self.row()['reason']),('red','执行失败',''))
        # A round that succeeded names nothing, whatever the receipt says.
        self.receipt(VIGIL_ROOT)
        self.sync['state']['lastResult'].update(status='ok',executionStatus='ok',skipped=True,skipSummary='bigbird-online/PULSE current')
        self.assertEqual((self.row()['status'],self.row()['reason']),('已同步',''))
    def test_an_alerted_skip_and_a_previous_failure_keep_their_own_words(self):
        self.sync['state']['lastResult'].update(status='ok',executionStatus='ok',skipped=True,
            skipSummary='bigbird-online/CollaborateWithAI blocked (already reported)')
        row=self.row()
        self.assertEqual(row['status'],'同步受阻（已告警）')
        self.assertEqual(row['reason'],'有仓库同步阻塞或失败，首次已告警，本轮按约定不重复告警。'
                         'ownermac · CollaborateWithAI：Vigil 工作区的未提交文件与 main 冲突（vigil-space/memory/2026-11/23.md）。')
        self.setUp()
        later=NOW+timedelta(minutes=20)
        for source in self.document['sources']: source['observed_at']=later.isoformat()
        row=next(r for r in a.metrics(self.document,later)[0][0]['value'] if r['id']=='checkout-follow')
        self.assertEqual(row['status'],'本轮结果待核验')
        self.assertEqual(row['reason'],'最后已知结果属于上一轮（09-18 12:17 执行失败），不代表本轮。'
                         'ownermac · CollaborateWithAI：Vigil 工作区的未提交文件与 main 冲突（vigil-space/memory/2026-11/23.md）。')
    def test_rows_stay_scalar(self):
        row=self.row()
        self.assertTrue(all(isinstance(v,(str,int,float,bool,type(None))) for v in row.values()))


CONVERGE=Path(__file__).parent/'fixtures/four-end-sync/converge.py'


class SyncReceiptEndToEndTests(unittest.TestCase):
    """The gate's RELAY_JOB_RUN_ID, through the convergence script on a real Git checkout, to the row naming the blocker.

    The script is the producer's fixed version (fixtures/four-end-sync/source.json), so CI needs no Coevolution checkout.
    """
    def setUp(self):
        self.tmp=Path(tempfile.mkdtemp());self.addCleanup(shutil.rmtree,self.tmp,ignore_errors=True)
        self.env=dict(PATH=os.environ.get('PATH','/usr/bin:/bin'),HOME=str(self.tmp),LC_ALL='C',GIT_CONFIG_NOSYSTEM='1',
                      GIT_CONFIG_GLOBAL=os.devnull,GIT_AUTHOR_NAME='t',GIT_AUTHOR_EMAIL='t@t',GIT_COMMITTER_NAME='t',GIT_COMMITTER_EMAIL='t@t')
        remote=self.tmp/'bigbird-online/CollaborateWithAI.git';remote.parent.mkdir()
        self.git(self.tmp,'init','-q','--bare','-b','main',str(remote))
        author,self.shared=self.tmp/'author',self.tmp/'shared'
        self.git(self.tmp,'clone','-q',str(remote),str(author))
        self.write(author,'PARA/aki-space/notes.md','base\n')
        self.git(author,'add','-A');self.git(author,'commit','-q','-m','base');self.git(author,'push','-q','origin','main')
        self.git(self.tmp,'clone','-q',str(remote),str(self.shared))
        for path in ('PARA/aki-space/notes.md',VIGIL,*ODD_NAMES): self.write(author,path,'upstream\n')
        self.git(author,'add','-A');self.git(author,'commit','-q','-m','next');self.git(author,'push','-q','origin','main')
        for path in ('PARA/aki-space/notes.md',VIGIL,*ODD_NAMES): self.write(self.shared,path,'local\n')
    def git(self,cwd,*args):
        subprocess.run(['git',*args],cwd=cwd,env=self.env,check=True,capture_output=True,timeout=30)
    @staticmethod
    def write(root,path,text):
        (root/path).parent.mkdir(parents=True,exist_ok=True);(root/path).write_text(text)
    def converge(self,gate_env):
        # As converge-hosts.sh runs each host: the run id only in the environment, none for a manual run.
        subprocess.run([sys.executable,'-I','-B',str(CONVERGE),'--root',f'{self.shared}=bigbird-online/CollaborateWithAI',
                        '--receipt',str(self.tmp/automation_source.SYNC_RECEIPT)],
                       env={**self.env,**gate_env},capture_output=True,timeout=120)
        return automation_source.read_checkout_sync(self.tmp)
    def row(self,sync):
        document=source_document();document['agent_workspaces']=dict(WORKSPACES)
        site=document['sources'][1];site['checkout_sync']=sync
        failed=job('pulse-four-end-sync',owner='pulse',delivery='none',skip_allowed=True,convergent=True,
                   schedule=dict(expr='17,47 * * * *',tz='Asia/Shanghai'))
        failed['state']['lastResult'].update(runId=RUN,scheduledFor='2026-09-18T04:17:00Z',startedAt='2026-09-18T04:17:00Z',
            finishedAt='2026-09-18T04:20:00Z',status='error',executionStatus='error')
        site['jobs']=[failed]
        return next(r for r in a.metrics(document,NOW)[0][0]['value'] if r['id']=='checkout-follow')
    def test_the_fixture_is_the_recorded_producer_version(self):
        source=json.loads((CONVERGE.parent/'source.json').read_text())
        self.assertEqual(hashlib.sha256(CONVERGE.read_bytes()).hexdigest(),source['sha256'])
    def test_this_rounds_receipt_names_every_blocker(self):
        sync=self.converge({'RELAY_JOB_RUN_ID':RUN})
        self.assertEqual((sync['relay_run_id'],sync['roots'][0]['status']),(RUN,'blocked'))
        # Every name arrives byte for byte, in byte order, however its characters would read in Git's messages.
        expected=sorted([dict(path='PARA/aki-space/notes.md',kind='tracked'),dict(path=VIGIL,kind='untracked'),
                         *(dict(path=name,kind='untracked') for name in ODD_NAMES)],key=lambda e:e['path'].encode())
        self.assertEqual(sync['roots'][0]['blocked_paths'],expected)
        self.assertEqual(self.row(sync)['reason'],'ownermac · CollaborateWithAI：Vigil 工作区的未提交文件与 main 冲突（vigil-space/memory/23.md），'
                         'Aki 工作区的未提交文件与 main 冲突（aki-space/agenda'+chr(92)+'nfeedback.md、aki-space/agenda | feedback.md、'
                         'aki-space/agenda'+chr(92)+'u2028feedback.md 等），Aki 工作区的未提交修改与 main 冲突（aki-space/notes.md）。')
    def test_a_manual_run_or_another_rounds_receipt_is_to_be_checked(self):
        for gate_env in ({},{'RELAY_JOB_RUN_ID':'11111111-2222-3333-4444-555555555555'},{'RELAY_JOB_RUN_ID':RUN.upper()}):
            reason=self.row(self.converge(gate_env))['reason']
            self.assertEqual(reason,'挡路原因待核验：ownermac 最近的同步回执不带该轮运行号，不能确认属于该轮。',gate_env)


class CheckoutReceiptReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.home=Path(self.tmp.name);self.path=self.home/automation_source.SYNC_RECEIPT
        self.path.parent.mkdir(parents=True)
    def write(self,value):
        self.path.write_text(json.dumps(value))
    def test_reads_each_roots_repository_status_and_reason_only(self):
        self.write(dict(schema='four_end_sync_convergence/v1',observed_at='2026-11-25T02:53:13+00:00',host='h',roots=[
            dict(VIGIL_ROOT,root='/x',repository='bigbird-online/CollaborateWithAI',before='a',target='b',status='blocked'),
            dict(root='/y',repository='bigbird-online/PULSE',status='current',after='b',dirty_paths=1)]))
        value=automation_source.read_checkout_sync(self.home)
        self.assertEqual(value,dict(status='available',observed_at='2026-11-25T02:53:13+00:00',roots=[
            dict(VIGIL_ROOT,repository='bigbird-online/CollaborateWithAI',status='blocked'),
            dict(repository='bigbird-online/PULSE',status='current')]))
        # The run that wrote it, only as a bounded text; a manual run writes none.
        for run,kept in ((RUN,True),('',False),(7,False),('x'*129,False)):
            receipt=json.loads(self.path.read_text());receipt['relay_run_id']=run;self.write(receipt)
            value=automation_source.read_checkout_sync(self.home)
            self.assertEqual(value.get('relay_run_id'),run if kept else None,run)
    def test_blocked_paths_are_kept_in_order_within_one_budget_or_left_out(self):
        def roots(*lists,**extra):
            self.write(dict(schema='four_end_sync_convergence/v1',observed_at='2026-11-25T02:53:13+00:00',roots=[
                dict(repository='bigbird-online/CollaborateWithAI',status='blocked',reason='git merge: x',blocked_paths=value,**extra)
                for value in lists]))
            value=automation_source.read_checkout_sync(self.home)
            self.assertEqual(value['status'],'available')
            return [(root.get('blocked_paths'),root.get('blocked_paths_truncated')) for root in value['roots']]
        entry=lambda path,kind='untracked':dict(path=path,kind=kind)
        # The exact bytes of a name that is not UTF-8 stay with the producer; Stats keeps the shown text and the kind.
        self.assertEqual(roots([dict(entry('a/\N{REPLACEMENT CHARACTER}'),path_hex='612fff')]),[([entry('a/\N{REPLACEMENT CHARACTER}')],None)])
        # Absent or malformed lists read as none, never as something guessed; the root itself stays.
        for bad in (None,'a',[],[entry('a'),7],[entry('a','other')],[entry('')],[dict(path=5,kind='tracked')],[dict(kind='tracked')]):
            self.assertEqual(roots(bad),[(None,None)],bad)
        limit=automation_source.SYNC_PATHS
        names=[entry(f'f{n:03d}') for n in range(limit+10)]
        self.assertEqual(roots(names),[(names[:limit],True)])
        # The budget is shared by every root; an entry that does not fit ends the list, never shortens a name.
        half=automation_source.SYNC_PATHS_CHARS//2
        first,second,third=[entry('a'*(half-1))],[entry('b'*(half-1)),entry('c'*3),entry('d')],[entry('e')]
        self.assertEqual(roots(first,second,third),[(first,None),(second[:1],True),(third,None)])
        # A list the script already cut says so.
        self.assertEqual(roots([entry('a')],blocked_paths_truncated=True),[([entry('a')],True)])
    def test_missing_or_invalid_receipt_is_unavailable(self):
        self.assertEqual(automation_source.read_checkout_sync(self.home),dict(status='unavailable'))
        for bad in (dict(schema='other',observed_at='2026-11-25T02:53:13+00:00',roots=[]),
                    dict(schema='four_end_sync_convergence/v1',observed_at='2026-11-25T02:53:13',roots=[]),
                    dict(schema='four_end_sync_convergence/v1',observed_at='2026-11-25T02:53:13+00:00',roots=[dict(status='blocked')])):
            self.write(bad)
            self.assertEqual(automation_source.read_checkout_sync(self.home),dict(status='unavailable'),bad)
    def test_the_site_reader_carries_the_receipt(self):
        root=self.home/'.local/share/pulse';(root/'config/relay').mkdir(parents=True)
        config=root/'config/relay/cron-jobs.json';state=root/'config/relay/state.json'
        config.write_text(json.dumps(dict(version=2,jobs=[])));state.write_text(json.dumps(dict(version=1,jobs={})))
        (root/'config/relay/paths.json').write_text(json.dumps(dict(schema='pulse_relay_paths/v1',site='tcloud',root=str(root),
            paths=dict(cronConfig=str(config),cronState=str(state)))))
        self.assertEqual(read_site(self.home,'tcloud',NOW.isoformat())['checkout_sync'],dict(status='unavailable'))
    def test_gather_carries_this_nodes_registry(self):
        with patch.object(automation_source,'read_site',return_value=dict(site='ownermac')), \
             patch.object(automation_source,'registered_workspaces',return_value={'x/':'aki'}) as registry:
            value=automation_source.gather(self.home)
        self.assertEqual(value['agent_workspaces'],{'x/':'aki'})
        self.assertEqual(registry.call_args.args[0],Path('/Users/owner/Coevolution'))
    def test_registry_names_each_workspace_once(self):
        registry=self.home/'ssot/registry.yaml';registry.parent.mkdir(parents=True)
        registry.write_text('agents:\n  vigil:\n    workspace: PARA/vigil-space/\n  a:\n    workspace: shared/\n'
                            '  b:\n    workspace: shared\n  c:\n    workspace: ../out/\n  d: {}\n')
        self.assertEqual(automation_source.registered_workspaces(self.home),{'PARA/vigil-space/':'vigil'})
        registry.write_text('agents: [unclosed')
        self.assertIsNone(automation_source.registered_workspaces(self.home))
        registry.unlink()
        self.assertIsNone(automation_source.registered_workspaces(self.home))


def host_node():
    """Any real Node for the test to exercise; the reader itself never searches for one."""
    import platform, pwd
    try:
        template=json.loads(automation_source.TOOLCHAIN_RUNTIMES.read_bytes())['node'][platform.system()]
        declared=template.format(home=pwd.getpwuid(os.getuid()).pw_dir)
    except (AttributeError,OSError,ValueError,KeyError):
        declared=None
    return shutil.which('node') or (declared if declared and os.access(declared,os.X_OK) else None)


class DefinitionNodeTests(unittest.TestCase):
    """The App starts the reader with PATH=/usr/bin:/bin:/usr/sbin:/sbin and no Node on it."""
    APP_PATH='/usr/bin:/bin:/usr/sbin:/sbin'
    JOB=dict(id='aki-19e4fb47ffb',enabled=True,owner='aki',schedule=dict(expr='0 12 * * *',tz='Asia/Shanghai'))
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.home=Path(self.tmp.name);root=self.home/'.local/share/pulse'
        (root/'config/relay').mkdir(parents=True);(root/'data/relay').mkdir(parents=True)
        config=root/'config/relay/cron-jobs.json';state=root/'data/relay/cron-jobs-state.json'
        (root/'config/relay/paths.json').write_text(json.dumps(dict(schema='pulse_relay_paths/v1',site='tcloud',root=str(root),paths=dict(cronConfig=str(config),cronState=str(state)))))
        config.write_text(json.dumps(dict(version=2,jobs=[self.JOB])))
        digest=hashlib.sha256(json.dumps(self.JOB,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()
        state.write_text(json.dumps(dict(version=1,jobs={self.JOB['id']:dict(definitionHash=digest,activatedAt='2026-09-18T00:00:00Z')})))
        self.declaration=self.home/'agent-runtimes.json'
    def declare(self,template):
        import platform
        self.declaration.write_text(json.dumps(dict(node={platform.system():template})))
    def read(self,which=None):
        # Account home stands in for the passwd home `{home}` expands to.
        real=getattr(automation_source,'definition_node',None)
        with patch.dict(os.environ,{'PATH':self.APP_PATH}), \
             patch.object(automation_source,'definition_node',lambda site:real(site,self.declaration,str(self.home)),create=True), \
             patch('shutil.which',return_value=which):
            return read_site(self.home,'tcloud',NOW.isoformat())
    def test_registered_node_verifies_definitions_without_node_on_path(self):
        node=host_node()
        if node is None:self.skipTest('no Node on this host')
        (self.home/'bin').mkdir();(self.home/'bin/node').symlink_to(node)
        self.declare('{home}/bin/node')
        value=self.read()
        self.assertEqual(value['status'],'available')
        self.assertTrue(value['jobs'][0]['definition_verified'])
        self.assertNotIn('definition_reason',value['jobs'][0]);self.assertNotIn('definition_check',value)
    def test_missing_registered_node_stays_unverified_with_a_readable_reason(self):
        node=host_node()
        self.declare('{home}/missing/node')
        # A Node found on some PATH is not the scheduler's declared runtime.
        value=self.read(which=node)
        job=value['jobs'][0]
        self.assertFalse(job['definition_verified'])
        self.assertIn('缺少定义校验依赖',job['definition_reason'])
        self.assertEqual(value['definition_check'],job['definition_reason'])
        d=source_document();d['sources'][0]['jobs']=[dict(job,**{k:v for k,v in globals()['job']().items() if k not in job})]
        row=next(r for r in a.metrics(d,NOW)[0][0]['value'] if r['id']=='daily-companion')
        self.assertEqual((row['color'],row['status']),('orange','配置待核验'))
        self.assertIn('缺少定义校验依赖',row['reason'])
        self.assertIsNone(row['last_result_at'])
    def test_unreadable_declaration_is_never_a_verified_definition(self):
        self.declaration.write_text('not json')
        self.assertFalse(self.read()['jobs'][0]['definition_verified'])


class InstalledControlReadTests(unittest.TestCase):
    def _site(self, home):
        config=home/".local/share/pulse/config/relay"; config.mkdir(parents=True)
        state=home/".local/share/pulse/data/relay"; state.mkdir(parents=True)
        paths={"cronConfig":str(config/"cron-jobs.json"),"cronState":str(state/"cron-state.json")}
        (config/"paths.json").write_text(json.dumps(dict(schema="pulse_relay_paths/v1",site="tcloud",root=str(home/".local/share/pulse"),paths=paths)))
        Path(paths["cronConfig"]).write_text(json.dumps(dict(version=2,jobs=[])))
        Path(paths["cronState"]).write_text(json.dumps(dict(version=1,jobs={})))
        return config/"automation-control.json"

    def test_reads_the_scheduler_control_file_directly(self):
        from pulse_stats.automation_source import read_site
        with tempfile.TemporaryDirectory() as t:
            home=Path(t); path=self._site(home)
            control=dict(schema="pulse_automation_control/v1",automatic_enabled=True,revision=2,reason="r",decision_ref="d",
                         updated_at="2026-10-19T05:00:00+00:00",entries={"job:aki-1":dict(owner="aki",enabled=True)})
            path.write_text(json.dumps(control)); path.chmod(0o600)
            with patch("pulse_stats.automation_source.subprocess.run") as run:
                result=read_site(home,"tcloud",NOW.isoformat())
            self.assertEqual(result["execution_control"],control)
            run.assert_not_called()

    def test_writable_or_malformed_control_is_unavailable(self):
        from pulse_stats.automation_source import read_site
        with tempfile.TemporaryDirectory() as t:
            home=Path(t); path=self._site(home)
            path.write_text(json.dumps(dict(schema="pulse_automation_control/v1",automatic_enabled=True)))
            path.chmod(0o600)
            self.assertEqual(read_site(home,"tcloud",NOW.isoformat())["execution_control"]["status"],"unavailable")
            path.write_text(json.dumps(dict(schema="pulse_automation_control/v1",automatic_enabled=True,revision=1,reason="r",
                                            decision_ref="d",updated_at="2026-10-19T05:00:00+00:00",entries={})))
            path.chmod(0o666)
            self.assertEqual(read_site(home,"tcloud",NOW.isoformat())["execution_control"]["status"],"unavailable")


class GatherTests(unittest.TestCase):
    def test_reads_this_node_locally_and_only_registered_peers(self):
        from pulse_stats import automation_source
        with tempfile.TemporaryDirectory() as t:
            home=Path(t);state=home/'.local/state/pulse/stats';state.mkdir(parents=True)
            peer=dict(id='tcloud',host='tcloud-node2',prefix=['runuser','-u','pulse','--'],python=automation_source.PEER_PYTHON,script='/x')
            (state/'refresh.json').write_text(json.dumps(dict(peers=[peer])))
            local=dict(schema=a.SCHEMA,site='ownermac',status='available',jobs=[])
            remote=dict(schema=a.SCHEMA,site='tcloud',status='available',jobs=[])
            with patch.object(automation_source,'read_site',return_value=local) as site, \
                 patch.object(automation_source,'read_peer',return_value=remote) as peers:
                value=automation_source.gather(home)
            self.assertEqual([s['site'] for s in value['sources']],['ownermac','tcloud',ORACLE])
            self.assertEqual(site.call_args.args[:2],(home,'ownermac'))
            self.assertEqual(peers.call_args.args[:2],(peer,'tcloud'))
    def test_oracle_is_read_over_its_registered_host_identity(self):
        from pulse_stats import automation_source
        with tempfile.TemporaryDirectory() as t:
            home=Path(t);state=home/'.local/state/pulse/stats';state.mkdir(parents=True)
            oracle=dict(id=ORACLE,host='pulse@oracle-node-1',python=automation_source.PEER_PYTHON,script='/x',transport='shared_ledger')
            (state/'refresh.json').write_text(json.dumps(dict(peers=[oracle])))
            report=dict(schema=a.SCHEMA,site=ORACLE,status='available',jobs=[])
            done=type('Done',(),dict(returncode=0,stdout=json.dumps(report)))
            with patch.object(automation_source,'read_site',return_value=dict(site='ownermac')), \
                 patch.object(automation_source.subprocess,'run',return_value=done) as run:
                value=automation_source.gather(home)
            self.assertEqual(value['sources'][2],report)
            self.assertEqual(value['sources'][1]['status'],'unavailable')
            command=run.call_args.args[0]
            self.assertEqual(command[-2],'pulse@oracle-node-1')
            self.assertEqual(command[-1].split()[:2],[automation_source.PEER_PYTHON,automation_source.PEER_SNAPSHOT])
            self.assertEqual(command[-1].split()[-2:],['--site',ORACLE])
            # Each node's registered prefix is exact: TCloud's account switch is not Oracle's.
            run.reset_mock()
            self.assertEqual(automation_source.read_peer(dict(oracle,prefix=['runuser','-u','pulse','--']),ORACLE,NOW.isoformat())['status'],'unavailable')
            run.assert_not_called()
    def test_each_node_declares_its_own_toolchain_checkout(self):
        from pulse_stats import automation_source
        seen=[]
        def read(path):
            seen.append(path);raise OSError('absent')
        with patch.object(Path,'read_bytes',autospec=True,side_effect=read):
            for site in automation_source.SITES:
                self.assertIsNone(automation_source.definition_node(site))
        self.assertEqual([str(p) for p in seen],['/Users/owner/Coevolution/ssot/toolchain/agent-runtimes.json',
            '/Users/owner/Coevolution/ssot/toolchain/agent-runtimes.json','/home/pulse/Coevolution/ssot/toolchain/agent-runtimes.json'])
    def test_unregistered_peer_is_unavailable_without_a_connection(self):
        from pulse_stats import automation_source
        with tempfile.TemporaryDirectory() as t:
            home=Path(t);state=home/'.local/state/pulse/stats';state.mkdir(parents=True)
            (state/'refresh.json').write_text(json.dumps(dict(peers=[])))
            with patch.object(automation_source,'read_site',return_value=dict(site='ownermac')), \
                 patch.object(automation_source.subprocess,'run') as run:
                value=automation_source.gather(home)
            run.assert_not_called()
            self.assertEqual(value['sources'][1]['status'],'unavailable')


class LayoutTests(unittest.TestCase):
    """Purpose groups and the two-line plan are reading aids; they never change a row's result."""
    def setUp(self):
        self.document=source_document()
        self.document['sources'][1]['execution_control']=dict(automatic_enabled=True,reason='逐项登记',
            decision_ref='WI422',updated_at=NOW.isoformat(),
            entries={'job:hypnos':dict(owner='amanda',enabled=True),'job:ken-heartbeat':dict(owner='ken',enabled=True),
                     'job:pulse-collab-inbox':dict(owner='pulse',enabled=True)})
        self.document['sources'][1]['jobs']=[
            job('hypnos',owner='amanda',delivery='none',schedule=dict(expr='0 1 * * *',tz='Asia/Shanghai')),
            job('ken-heartbeat',owner='ken',delivery='none',schedule=dict(expr='30 9 * * 1',tz='Asia/Shanghai')),
            job('aki-podcast-weekly-collect',owner='aki',schedule=dict(expr='0 22 * * 5',tz='Asia/Shanghai')),
            inbox_job('pulse-collab-inbox','pulse','2026-09-18T04:20:00Z','2026-09-18T04:21:00Z')]
    def rows(self):
        return {r['id']:r for r in a.metrics(self.document,NOW)[0][0]['value']}
    def test_shipped_groups_are_consistent_and_each_difference_is_named(self):
        from pulse_stats import automation_layout as layout
        cfg=layout.groups()
        self.assertEqual(layout.check_groups(cfg,catalog()),[])
        self.assertEqual([g['title'] for g in cfg['groups']],['资讯交付','巡检与异常处理','睡眠与整理','报告与复盘','同步与协作保障'])
        bad=deepcopy(cfg)
        bad['groups'][1]['rows'].append('morning-news');bad['groups'][2]['rows'].append('no-such-row')
        bad['groups'][3]['jobs'].append('(');bad['groups'].append(deepcopy(bad['groups'][0]))
        diffs=layout.check_groups(bad,catalog())
        self.assertIn('morning-news 同时归入用途 content 与 patrol',diffs)
        self.assertIn('用途 metabolism 的 no-such-row 不在服务目录',diffs)
        self.assertIn('用途 reports 的任务规则无效：(',diffs)
        self.assertIn('用途 id 缺失或重复：content',diffs)
        self.assertEqual((cfg['unassigned']['title'],cfg['inactive']['title']),('用途待确认','未激活'))
        bad=deepcopy(cfg);del bad['inactive']
        self.assertEqual(layout.check_groups(bad,catalog()),['用途分组缺 unassigned、inactive 或 groups'])
        bad=deepcopy(cfg);bad['inactive']['id']=bad['unassigned']['id']
        self.assertIn('unassigned 与 inactive 的 id 缺失或相同',layout.check_groups(bad,catalog()))
    def test_each_row_has_one_group_and_unknown_purpose_stays_visible(self):
        rows=self.rows()
        got={k:(r['category'],r['category_title']) for k,r in rows.items()}
        self.assertEqual(got['collab-inbox'],('patrol','巡检与异常处理'))
        self.assertEqual(got['job:ownermac:hypnos'],('metabolism','睡眠与整理'))
        # A row that is not running sits in「未激活」and names the purpose it belongs to.
        origin={k:r['category_origin_title'] for k,r in rows.items()}
        self.assertEqual((origin['morning-news'],origin['s3-weekly'],origin['checkout-follow']),('资讯交付','报告与复盘','同步与协作保障'))
        self.assertEqual(got['job:ownermac:ken-heartbeat'],('ungrouped','用途待确认'))
        self.assertEqual(rows['job:ownermac:ken-heartbeat']['category_rank'],5)
        self.assertTrue(all(r['category_origin_title']=='' for r in rows.values() if r['color']!='gray'))
        self.assertTrue(all(isinstance(v,(str,int,float,bool)) or v is None for r in rows.values() for v in r.values()))
    def test_rows_not_running_move_to_inactive_and_keep_their_origin(self):
        self.document['sources'][1]['jobs'].append(job('agy-smoke',owner='pulse'))
        rows=self.rows()
        gray={k:r for k,r in rows.items() if r['color']=='gray'}
        self.assertTrue(gray)
        for key,row in rows.items():
            self.assertEqual(row['category']=='inactive',key in gray,key)
        self.assertTrue(all((r['category_title'],r['category_rank'])==('未激活',6) for r in gray.values()))
        # An unpermitted job, a paused service and a job of no known purpose each name where they came from.
        podcast=rows['job:ownermac:aki-podcast-weekly-collect']
        self.assertEqual((podcast['status'],podcast['category_origin_title'],podcast['reason'],podcast['expectation']),
                         ('未获许可','资讯交付','',''))
        paused=rows['s1-daily']
        self.assertEqual((paused['status'],paused['category_origin_title'],paused['reason'],paused['progress']),
                         ('暂停待恢复','报告与复盘','10-19 决定恢复，至今未部署',''))
        self.assertEqual((rows['wi-patrol']['category_origin_title'],rows['job:ownermac:agy-smoke']['category_origin_title']),
                         ('巡检与异常处理','用途待确认'))
        # The status carries no「未运行 · 」prefix: the group already says so.
        self.assertFalse(any(r['status'].startswith('未运行') for r in rows.values()))
        # A purpose keeps only what runs.
        self.assertEqual({r['color'] for r in rows.values() if r['category']=='reports'},set())
        self.assertEqual({r['color'] for r in rows.values() if r['category']=='metabolism'},{'green'})
    def test_named_jobs_join_their_purpose(self):
        from pulse_stats import automation_layout as layout
        cfg=layout.groups()
        got={j:layout.category('job:ownermac:'+j,j,cfg)['category_title'] for j in ('marsh-daily-stock','scherzoo-gaokao-weekly-push',
            'scherzoo-gaokao-restock','scherzoo-gaokao-daily-grading','steward-heartbeat','pulse-weekly-kr-review',
            'amanda-675-wi368-deadline','amanda-675-hypnos-check-1125','agy-smoke')}
        self.assertEqual(got,{'marsh-daily-stock':'资讯交付','scherzoo-gaokao-weekly-push':'资讯交付','scherzoo-gaokao-restock':'资讯交付',
            'scherzoo-gaokao-daily-grading':'资讯交付','steward-heartbeat':'报告与复盘','pulse-weekly-kr-review':'报告与复盘',
            'amanda-675-wi368-deadline':'睡眠与整理','amanda-675-hypnos-check-1125':'睡眠与整理','agy-smoke':'用途待确认'})
    def test_a_row_states_only_its_own_facts(self):
        site=self.document['sources'][1]
        site['execution_control']['entries'].update({f'job:{j}':dict(owner='ken',enabled=True) for j in ('ken-skip','ken-due','ken-run','ken-done')})
        skipped=job('ken-skip',owner='ken',delivery='none',skip_allowed=True)
        skipped['state']['lastResult'].update(skipped=True,deliveryStatus='skipped',skipSummary='SKIP')
        due=job('ken-due',owner='ken',delivery='none',schedule=dict(expr='0 18 * * 0',tz='Asia/Shanghai'),
                state=dict(definitionHash=HASH,activatedAt='2026-09-18T00:00:00Z'))
        site['jobs']+=[skipped,due,job('ken-run',owner='ken',delivery='none',current_run_live=True),job('ken-done',owner='ken',delivery='none')]
        rows=self.rows()
        got={j:tuple(rows['job:ownermac:'+j][k] for k in ('status','reason','expectation','progress')) for j in ('ken-skip','ken-due','ken-run','ken-done')}
        self.assertEqual(got,{'ken-skip':('本轮跳过（有据）','','',''),'ken-due':('未到时间','','',''),'ken-run':('执行中','','',''),
                              'ken-done':('已执行 · 未核验','未配业务结果检查，只能确认程序跑完','','')})
        # A failed round has no standing gap: its status is the fact.
        site['jobs'][-1]['state']['lastResult'].update(status='error',executionStatus='error')
        failed=self.rows()['job:ownermac:ken-done']
        self.assertEqual((failed['color'],failed['status'],failed['reason']),('red','执行失败',''))
    def test_s1_weekly_reads_the_registered_job_and_ken_wakes_are_content(self):
        site=self.document['sources'][1]
        site['execution_control']['entries'].update({f'job:{j}':dict(owner=o,enabled=True)
            for j,o in (('amanda-s1-weekly','amanda'),('ken-wake-morning','ken'),('ken-wake-publish','ken'))})
        old=job('amanda-19dc81d7811',owner='amanda',enabled=False,retired_state_only=True)
        old['state']['lastResult'].update(status='error',deliveryStatus='failed')
        old['state']['unresolvedResults']=[deepcopy(old['state']['lastResult'])]
        pending=dict(state=dict(definitionHash=HASH,activatedAt='2026-09-18T00:00:00Z'),delivery='none')
        site['jobs']+=[old,job('amanda-s1-weekly',owner='amanda',schedule=dict(expr='0 18 * * 0',tz='Asia/Shanghai'),**pending),
            job('ken-wake-morning',owner='ken',schedule=dict(expr='0 10 * * *',tz='Asia/Shanghai'),**pending),
            job('ken-wake-publish',owner='ken',schedule=dict(expr='45 11 * * *',tz='Asia/Shanghai'),**pending)]
        rows=self.rows()
        weekly=rows['s1-weekly']
        self.assertEqual((weekly['reference'],weekly['node'],weekly['category']),('amanda-s1-weekly','ownermac','reports'))
        self.assertEqual((weekly['plan_head'],weekly['plan_sub'],weekly['mapping']),('每周日','18:00',''))
        # The replaced definition's failure stays in history; it is neither a row nor settled.
        self.assertIn('ownermac · amanda-19dc81d7811 · 上期欠交 1 轮',weekly['history'])
        self.assertIn('（已退役任务）',weekly['history'])
        self.assertFalse(any(k.endswith((':amanda-s1-weekly',':amanda-19dc81d7811')) for k in rows))
        for name in ('ken-wake-morning','ken-wake-publish'):
            self.assertEqual(rows['job:ownermac:'+name]['category'],'content')
    def test_a_one_time_job_shows_its_moment_and_its_single_result(self):
        from pulse_stats.automation_layout import describe
        self.assertEqual(describe(dict(at='2026-11-25T00:30:00.000Z',tz='Asia/Shanghai')),('一次 11-25','08:30'))
        self.assertEqual(describe(dict(at='2026-11-25T00:30:00.000Z',tz='UTC')),('一次 11-25','00:30 (UTC)'))
        self.assertEqual(describe(dict(at='2026-11-25T08:30',tz='Asia/Shanghai')),('计划未知',''))
        # Another year than the snapshot's (Beijing time) is named; 2026-12-31T16:30Z is already 2027 there.
        self.assertEqual(describe(dict(at='2027-11-25T00:30:00.000Z',tz='Asia/Shanghai'),NOW),('一次 2027-11-25','08:30'))
        self.assertEqual(describe(dict(at='2026-11-25T00:30:00.000Z',tz='Asia/Shanghai'),NOW),('一次 11-25','08:30'))
        self.assertEqual(describe(dict(at='2026-11-25T00:30:00.000Z',tz='Asia/Shanghai'),datetime(2026,12,31,16,30,tzinfo=timezone.utc)),
                         ('一次 2026-11-25','08:30'))
        site=self.document['sources'][1]
        names=('ken-once-ahead','ken-once-done','ken-once-woke','ken-once-failed','ken-once-deferred',
               'ken-once-claimed','ken-once-unseen','ken-once-late','ken-once-off')
        site['execution_control']['entries'].update({f'job:{j}':dict(owner='ken',enabled=True) for j in names})
        at='2026-09-18T04:00:00.000Z'
        empty=dict(definitionHash=HASH,activatedAt='2026-09-18T00:00:00Z')
        def once(name,state=None,**receipt):
            """A one-time job at `at`; `receipt` updates its run's receipt (`lastResult`), none when `state` is given."""
            value=job(name,owner='ken',delivery='none',schedule=dict(at=at,tz='Asia/Shanghai'))
            own=dict(value['state'].pop('lastResult'),scheduledFor=at,**receipt)
            value['state']=dict(empty,**state) if state is not None else dict(empty,onceFiredFor=at,lastResult=own)
            return value
        # `done` is a state written before Relay recorded the trigger and the claim: the same receipt rules read it.
        done=once('ken-once-done');done['state'].pop('onceFiredFor')
        site['jobs']+=[job('ken-once-ahead',owner='ken',delivery='none',schedule=dict(at='2026-09-19T00:30:00.000Z',tz='Asia/Shanghai'),state=empty),
            done,once('ken-once-woke',trigger='cron',skipped=True,reasonCode='wake_delivered',deliveryStatus='skipped'),
            once('ken-once-failed',status='error',executionStatus='error'),
            once('ken-once-deferred',trigger='cron',status='error',executionStatus='error',deferred=True),
            # Claimed with no receipt; neither claimed nor run; and a moment before this definition became active.
            once('ken-once-claimed',state=dict(onceFiredFor=at)),once('ken-once-unseen',state={}),
            once('ken-once-late',state=dict(activatedAt='2026-09-18T04:10:00Z')),
            dict(once('ken-once-off'),enabled=False)]
        rows=self.rows()
        got={j[9:]:tuple(rows['job:ownermac:'+j][k] for k in ('color','status','reason','plan_head','plan_sub','next_at'))
             for j in names if 'job:ownermac:'+j in rows}
        plan=('一次 09-18','12:00',None)
        self.assertEqual(got,{'ahead':('green','未到时间','','一次 09-19','08:30','2026-09-19T00:30:00+00:00'),
            # After its run the job shows that run's result; no next round is not a gap.
            'done':('green','已执行 · 未核验','未配业务结果检查，只能确认程序跑完',*plan),
            'woke':('green','已唤醒','',*plan),
            'failed':('red','执行失败','',*plan),
            'deferred':('orange','等待重试','',*plan),
            'claimed':('orange','结果待核验','调度器已认领这一次，未见运行结果；不会用历史记录补猜。',*plan),
            # Whether the scheduler will still run it is not this row's to say.
            'unseen':('orange','时刻已过，未见运行记录','',*plan),
            'late':('orange','时刻已过，未见运行记录','',*plan)})
        self.assertEqual({rows['job:ownermac:'+n]['history'] for n in ('ken-once-done','ken-once-woke','ken-once-unseen')},{''})
        self.assertEqual(rows['job:ownermac:ken-once-done']['plan'],'once 2026-09-18T04:00:00.000Z (Asia/Shanghai)')
        # A day after its moment a job that succeeded is finished and leaves the board;
        # a failed or unseen one stays until its owner edits or deletes it.
        self.document['sources']=[dict(source,observed_at='2026-09-19T04:00:00+00:00') for source in self.document['sources']]
        later=a.metrics(self.document,datetime(2026,9,19,4,0,tzinfo=timezone.utc))[0][0]['value']
        shown={r['id'][22:]:r['status'] for r in later if r['id'].startswith('job:ownermac:ken-once-')}
        self.assertTrue({'done','woke'}.isdisjoint(shown))
        self.assertEqual({k:shown[k] for k in ('failed','claimed','unseen')},
                         {'failed':'执行失败','claimed':'结果待核验','unseen':'时刻已过，未见运行记录'})
        self.document['sources']=[dict(source,observed_at='2026-09-19T03:59:00+00:00') for source in self.document['sources']]
        before=a.metrics(self.document,datetime(2026,9,19,3,59,tzinfo=timezone.utc))[0][0]['value']
        self.assertTrue({'done','woke'} <= {r['id'][22:] for r in before if r['id'].startswith('job:ownermac:ken-once-')})
        next_year=job('ken-once-ahead',owner='ken',delivery='none',schedule=dict(at='2027-01-02T00:30:00.000Z',tz='Asia/Shanghai'),state=empty)
        self.document['sources'][1]['jobs']=[next_year]
        row=next(r for r in a.metrics(self.document,datetime(2026,9,19,3,59,tzinfo=timezone.utc))[0][0]['value'] if r['id']=='job:ownermac:ken-once-ahead')
        self.assertEqual((row['plan_head'],row['plan_sub']),('一次 2027-01-02','08:30'))
    def test_a_one_time_row_is_in_flight_only_for_its_own_round(self):
        """A live run of an old definition, another moment or another trigger is not the round; the row says it runs."""
        at='2026-09-18T04:00:00.000Z'
        def live(name,schedule,**run):
            value=job(name,owner='ken',delivery='none',schedule=dict(at=schedule,tz='Asia/Shanghai'),current_run_live=True)
            value['state'].pop('lastResult')
            value['state']['currentRun']=dict(dict(definitionHash=HASH,phase='running',startedAt='2026-09-18T04:00:01Z',
                scheduledFor=at,trigger='cron'),**run)
            return value
        cases={'own':live('ken-own',at),'queued':live('ken-queued',at,phase='queued'),'retry':live('ken-retry',at,trigger='reconcile'),
               # The job was moved to tomorrow while the old definition's run still runs.
               'moved':live('ken-moved','2026-09-19T00:30:00.000Z',definitionHash='b'*64),
               'other-moment':live('ken-other-moment',at,scheduledFor='2026-09-18T04:01:00.000Z'),
               'event':live('ken-event',at,trigger='event'),'untagged':live('ken-untagged',at,trigger=None)}
        got={n:a._safe_stage(j,NOW) for n,j in cases.items()}
        self.assertEqual({n:r[:2] for n,r in got.items()},{'own':('orange','执行中'),'queued':('orange','排队中'),
            'retry':('orange','执行中'),'moved':('green','未到时间'),'other-moment':('orange','时刻已过，未见运行记录'),
            'event':('orange','时刻已过，未见运行记录'),'untagged':('orange','时刻已过，未见运行记录')})
        for name in ('moved','other-moment','event','untagged'):
            self.assertIn('另有一次运行仍在进行，不属本轮',got[name][2],name)
        self.assertEqual(got['own'][2],'')
    def test_a_moved_one_time_job_reads_its_own_moment_however_the_old_run_ends(self):
        """Relay starts the new moment only after the old moment's run ends (one run in flight); each state on the way.

        The old definition's receipt never stands for the new moment: no step reads 结果待核验 or 上期欠交 for it,
        and the old round's failure stays the old definition's history.
        """
        at,old_at='2026-09-18T04:00:00.000Z','2026-09-18T02:00:00.000Z'
        old_run=dict(runId='run-old',definitionHash='b'*64,trigger='cron',scheduledFor=old_at,startedAt='2026-09-18T02:00:01Z',phase='running')
        old_failed=dict(old_run,finishedAt='2026-09-18T04:05:00Z',status='error',executionStatus='error',deliveryStatus='skipped',deferred=False)
        own=dict(runId='run-new',definitionHash=HASH,trigger='reconcile',scheduledFor=at,startedAt='2026-09-18T04:05:30Z',
                 finishedAt='2026-09-18T04:06:00Z',status='ok',executionStatus='ok',deliveryStatus='skipped',deferred=False)
        deferred=dict(own,status='error',executionStatus='error',deferred=True)
        retry=dict(definitionHash=HASH,trigger='reconcile',scheduledFor=at,startedAt='2026-09-18T04:25:00Z',phase='running')
        base=dict(definitionHash=HASH,activatedAt='2026-09-18T01:00:00Z')
        steps={'old-running':(dict(base,onceFiredFor=old_at,currentRun=old_run),True),
               'old-ended':(dict(base,onceFiredFor=old_at,lastResult=old_failed,unresolvedResults=[old_failed]),False),
               'new-ran':(dict(base,onceFiredFor=at,lastResult=own,unresolvedResults=[old_failed]),False),
               'new-waits':(dict(base,onceFiredFor=at,lastResult=deferred,unresolvedResults=[old_failed,deferred]),False),
               'new-retried':(dict(base,onceFiredFor=at,lastResult=deferred,unresolvedResults=[old_failed,deferred],currentRun=retry),True)}
        site=self.document['sources'][1]
        for name,(state,running) in steps.items():
            site['execution_control']['entries']['job:ken-moved-'+name]=dict(owner='ken',enabled=True)
            site['jobs'].append(job('ken-moved-'+name,owner='ken',delivery='none',schedule=dict(at=at,tz='Asia/Shanghai'),
                                    state=state,current_run_live=running))
        rows=self.rows()
        got={n:(rows['job:ownermac:ken-moved-'+n]['status'],rows['job:ownermac:ken-moved-'+n]['history']) for n in steps}
        old_history=lambda n:f'ownermac · ken-moved-{n} · 旧定义未核销 1 轮（09-18 10:00 执行失败）'
        self.assertEqual(got,{'old-running':('时刻已过，未见运行记录',''),'old-ended':('时刻已过，未见运行记录',old_history('old-ended')),
            'new-ran':('已执行 · 未核验',old_history('new-ran')),'new-waits':('等待重试',old_history('new-waits')),
            'new-retried':('执行中',old_history('new-retried'))})
        self.assertIn('另有一次运行仍在进行，不属本轮',rows['job:ownermac:ken-moved-old-running']['reason'])
    def test_a_one_time_rounds_deferred_receipt_is_not_owed_while_the_row_shows_that_round(self):
        at='2026-09-18T04:00:00.000Z'
        deferred=dict(runId='run-limit',definitionHash=HASH,trigger='cron',scheduledFor=at,startedAt='2026-09-18T04:00:01Z',
            finishedAt='2026-09-18T04:01:00Z',status='error',executionStatus='error',deliveryStatus='skipped',deferred=True)
        retry=dict(definitionHash=HASH,trigger='reconcile',scheduledFor=at,startedAt='2026-09-18T04:25:00Z',phase='running')
        old=dict(deferred,runId='run-old',definitionHash='b'*64)
        base=dict(definitionHash=HASH,activatedAt='2026-09-18T00:00:00Z',onceFiredFor=at,lastResult=deferred)
        # Concurrency 2: an old definition's run, the live currentRun, beside this round's wait.
        other=dict(retry,definitionHash='b'*64,scheduledFor='2026-09-18T02:00:00.000Z',trigger='cron')
        # A deferred receipt of this definition that the schedule did not start is not the round's wait.
        event=dict(deferred,runId='run-event',trigger='event')
        cases={'waiting':(dict(base,unresolvedResults=[deferred]),False),
               'beside':(dict(base,unresolvedResults=[old,deferred],currentRun=other),True),
               'event':(dict(base,lastResult=event,unresolvedResults=[event]),False),
               'running':(dict(base,unresolvedResults=[deferred],currentRun=retry),True),
               'queued':(dict(base,unresolvedResults=[deferred],currentRun=dict(retry,phase='queued')),True),
               # Another definition's round stays owed beside it.
               'old':(dict(base,unresolvedResults=[old,deferred],currentRun=retry),True)}
        site=self.document['sources'][1]
        for name,(state,running) in cases.items():
            site['execution_control']['entries']['job:ken-once-'+name]=dict(owner='ken',enabled=True)
            site['jobs'].append(job('ken-once-'+name,owner='ken',delivery='none',schedule=dict(at=at,tz='Asia/Shanghai'),
                                    state=state,current_run_live=running))
        rows=self.rows()
        got={n:(rows['job:ownermac:ken-once-'+n]['status'],rows['job:ownermac:ken-once-'+n]['history']) for n in cases}
        self.assertEqual(got,{'waiting':('等待重试',''),'running':('执行中',''),'queued':('排队中',''),
            'beside':('等待重试','ownermac · ken-once-beside · 旧定义未核销 1 轮（09-18 12:00 执行失败）'),
            'event':('执行失败',''),
            'old':('执行中','ownermac · ken-once-old · 旧定义未核销 1 轮（09-18 12:00 执行失败）')})
    def test_plan_has_two_lines_from_the_actual_schedule(self):
        from pulse_stats.automation_layout import describe, plan_lines
        cases={'15 6 * * *':('每日','06:15'),'0 22 * * 5':('每周五','22:00'),'30 8 * 11,12 1':('每周一','08:30 · 11、12月'),
               '17,47 * * * *':('每小时',':17 / :47'),'*/30 * * * *':('每30分',''),'1-59/10 * * * *':('每10分',':01 起'),
               '0 9 1 * *':('0 9 1 * *',''),'* * * * *':('每分钟',''),
               # A fixed month and day recurs yearly; it is neither a one-off nor shown as the raw expression.
               '0 23 24 11 *':('每年 11-24','23:00'),'30 8 25 11 *':('每年 11-25','08:30'),'0 23 24 11 1':('0 23 24 11 1',''),
               # 02-29 exists only in leap years; a day its month never has is no cadence at all.
               '30 8 28 2 *':('每年 02-28','08:30'),'30 8 29 2 *':('闰年 02-29','08:30'),'30 8 30 2 *':('30 8 30 2 *',''),
               '0 9 31 4 *':('0 9 31 4 *','')}
        for expr,lines in cases.items():
            self.assertEqual(describe(dict(expr=expr,tz='Asia/Shanghai')),lines)
        self.assertEqual(describe(dict(expr='0 12 * * *',tz='UTC')),('每日','12:00 (UTC)'))
        self.assertEqual(describe(dict(expr='0 23 24 11 *',tz='UTC')),('每年 11-24','23:00 (UTC)'))
        self.assertEqual(plan_lines([dict(expr='0 3 * * *',tz='Asia/Shanghai'),dict(expr='*/30 * * * *',tz='Asia/Shanghai')],('',''))
                         ,dict(plan_head='每日 03:00',plan_sub='每30分'))
        rows=self.rows()
        self.assertEqual((rows['job:ownermac:hypnos']['plan_head'],rows['job:ownermac:hypnos']['plan_sub']),('每日','01:00'))
        self.assertEqual((rows['s1-daily']['plan_head'],rows['s1-daily']['plan_sub']),('计划未定','未部署 · 暂停'))
        self.assertEqual((rows['collab-inbox']['plan_head'],rows['collab-inbox']['plan_sub']),('每20分',''))
        self.document['sources'].pop()
        self.document['sources'].append(dict(self.document['sources'][0],site='oracle-node-1',status='unavailable'))
        self.assertEqual((self.rows()['s1-daily']['plan_head'],self.rows()['s1-daily']['plan_sub']),('计划未知','来源待核验'))


class ZoneContractTests(unittest.TestCase):
    """`schedule.tz` as this reader reads it: `UTC`, or a name zoneinfo lists in exactly that spelling."""
    # Relay's scheduler is tested against the same names (scheduler-once: writes a zone only in the spelling ...):
    # every name Relay writes is read here; a name Relay only still loads from an old definition may be unknown here.
    TABLE={'PST':False,'us/eastern':False,'ASIA/KOLKATA':False,'Asia/Calcutta':True,'Asia/Shanghai':True,
           'Asia/Kolkata':True,'US/Eastern':True,'UTC':True,'Etc/GMT-8':True,'+08:00':False,'EST':True,'GMT':True,
           'Mars/Olympus':False,'':False}
    def test_the_reader_reads_the_names_zoneinfo_lists_and_no_other_spelling(self):
        from pulse_stats import automation_layout
        from pulse_stats.automation_layout import describe, schedule_zone
        # The verdicts are fixed, not the host's tzdata: the lookup sees every name of the table but the unknown ones.
        known=frozenset(tz for tz,taken in self.TABLE.items() if taken)|{'America/Coyhaique'}
        with patch.object(automation_layout,'_zones',lambda:known):
            self.assertEqual({tz:schedule_zone(tz) is not None for tz in self.TABLE},self.TABLE)
            self.assertIsNone(schedule_zone(None));self.assertIsNone(schedule_zone(8))
            at='2026-11-25T00:30:00.000Z'
            for tz,taken in self.TABLE.items():
                plan=describe(dict(at=at,tz=tz))
                self.assertEqual(plan[0].startswith('一次 11-2'),taken,tz)
                self.assertEqual(describe(dict(expr='30 8 * * *',tz=tz))[0]=='每日',taken,tz)
                if not taken:
                    self.assertEqual(plan,('计划未知',''),tz)
                    with self.assertRaises(ValueError,msg=tz):
                        a.slots('30 8 * * *',tz,'2026-11-25T00:30:00+00:00','2026-11-24T00:00:00+00:00')
            self.assertEqual(describe(dict(at=at,tz='Asia/Kolkata')),('一次 11-25','06:00 (Asia/Kolkata)'))
            # A recurring row with a zone this reader cannot read cannot settle its slot: it is to be checked, not judged.
            self.assertEqual(a._safe_stage(job(schedule=dict(expr='0 12 * * *',tz='PST')),NOW)[:2],('orange','本轮结果待核验'))
    def test_a_name_missing_from_this_hosts_zoneinfo_makes_only_that_row_unknown(self):
        """A newer zone than the host's tzdata (America/Coyhaique before 2025b): that row's plan is unknown, the rest read."""
        from pulse_stats import automation_layout
        from pulse_stats.automation_layout import describe
        known=frozenset({'Asia/Shanghai','UTC'})
        d=source_document()
        d['sources'][1]['execution_control']=dict(automatic_enabled=True,reason='r',decision_ref='d',updated_at=NOW.isoformat(),
            entries={f'job:{n}':dict(owner='ken',enabled=True) for n in ('ken-new-zone','ken-shanghai')})
        d['sources'][1]['jobs']=[job('ken-new-zone',owner='ken',delivery='none',schedule=dict(expr='0 9 * * *',tz='America/Coyhaique')),
                                 job('ken-shanghai',owner='ken',delivery='none',schedule=dict(expr='0 12 * * *',tz='Asia/Shanghai'))]
        with patch.object(automation_layout,'_zones',lambda:known):
            self.assertEqual(describe(dict(expr='0 9 * * *',tz='America/Coyhaique')),('计划未知',''))
            rows={r['id']:r for r in a.metrics(d,NOW)[0][0]['value']}
        self.assertEqual(rows['job:ownermac:ken-new-zone']['plan_head'],'计划未知')
        self.assertEqual(rows['job:ownermac:ken-new-zone']['color'],'orange')
        self.assertEqual((rows['job:ownermac:ken-shanghai']['plan_head'],rows['job:ownermac:ken-shanghai']['status']),('每日','已执行 · 未核验'))

if __name__=='__main__':unittest.main()
