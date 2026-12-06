"""Verify installed Stats against completed publications and their publisher.

A generated file is not a completed publication. Wait for the publisher's
receipt of that exact dashboard before refreshing the actual App. A ledger
publication this node made itself is then recomputed from the ledger it
queried; a remote publisher's ledger publication is refused, since its price
evidence stays on the publisher. A pulse_meter publication is checked for
consistency with its publisher's receipt: this deployment check does not
recompute it, and its calculation is the publisher engine's own contract
(specs/stats-query-dashboard.md).
Never collect sources, edit ledgers, mint quota or clear incidents here; the
only file written is the record of the publication a deployment readback accepted.
"""
from __future__ import annotations
import argparse
from datetime import datetime, timedelta, timezone
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[3]
sys.path[:0]=[str(ROOT/'ComputeCost'),str(ROOT/'Stats/exporter')]
from pulse_compute_cost.ledger import UsageLedger
from pulse_compute_cost.receipts import Receipt, digest, digest_sequence
from pulse_compute_cost.collaboration_query import CollaborationQuery, CollaborationQuerySession
from pulse_stats.cost_dashboard import expand_transport_cost_dashboard, load_cost_dashboard, usage_metrics
from pulse_stats.codex_quota import load_quota
from pulse_stats.cc_quota import load_quota as load_cc_quota


def publisher_ledger(registry):
    """The receipt source the installed publisher actually queried.

    A registry that names the installed core publishes from its observation
    stream; local ledger files are then only original inputs.
    """
    if registry.get('observation_core_entrypoint'):
        from pulse_compute_cost.observation_authority import registered_ledger
        return registered_ledger(registry)
    ledger=UsageLedger(registry['ledger_root'])
    with (Path(registry['ledger_root'])/'.usage-ledger.lock').open('rb') as lock:
        fcntl.flock(lock.fileno(),fcntl.LOCK_SH);batches=ledger._receipt_batches()
    class FrozenLedger:
        def receipt_snapshot(self, *, as_of=None, watermark=None):
            indexes=[i for i,b in enumerate(batches) if watermark is None or b['sequence']<=watermark]
            selected=[batches[i] for i in indexes]
            facts=[r for i in indexes for r in ledger._receipt_cache_rows[i]]
            last=selected[-1] if selected else None
            return {'facts':facts,'watermark':last['sequence'] if last else 0,
                    'recorded_at':last['recorded_at'] if last else None,
                    'sha256':digest_sequence(r.to_dict() for r in facts)}
    return FrozenLedger()


def retained_catalog_witness(view, catalog):
    # A cache hit retains the original query witness; a later retrieval of
    # identical content is not permission to relabel its report digest.
    from pulse_compute_cost.receipts import digest
    from pulse_compute_cost.events import parse_timestamp
    observed = view['catalog_observed_at']
    if (view['catalog_sha256'] != digest(catalog['catalog']) or
            parse_timestamp(observed, 'view catalog') > parse_timestamp(catalog['retrieved_at'], 'saved catalog')):
        raise AssertionError('published calculation price witness differs')
    return observed


# Two existing refreshes, one half-hour scheduler gap, then query/restart.
# This verifier budget does not raise the production latency or freshness limit.
DEFAULT_READBACK_TIMEOUT = 55 * 60
# One full triggered ledger cycle of this node (observed 15-25 minutes) plus the
# App restart: the same budget as Stats/deploy.py PUBLISHER_WAIT_SECONDS.
TRIGGERED_READBACK_TIMEOUT = 40 * 60
# A remote publisher is not triggered from here; its next round is awaited. A
# pulse_meter publisher publishes when its watermark moved and at the latest
# METER_REPUBLISH_SECONDS (15 minutes) after its last publication, on a
# 120-second tick; this node pulls every 120 seconds. One such bound, tick,
# round and pull, plus the App restart.
AWAITED_READBACK_TIMEOUT = 25 * 60
PUBLISHER_LABEL = 'io.coevolution.pulse.stats.cost-refresh'
PUBLICATION_RECEIPT = 'publication-receipt-v1.json'
PUBLICATION_RECEIPT_SCHEMA = 'pulse_stats_publication_receipt/v1'
METER_ENGINE = 'pulse_meter'
LEDGER_ENGINE = 'collaboration_query'
# A remote publisher's ledger cycle prices from its own managed catalog, which no
# pull brings here, and one cycle (29-75 minutes on Oracle) outlasts a readback:
# such a publication is refused, not awaited or recomputed.
REMOTE_LEDGER_UNSUPPORTED = ('remote ledger publication is not verifiable by deployment acceptance; '
                             'switch the publisher to pulse_meter or verify on the publisher')
# deployment.json of a completed App and reader deployment that awaits this readback.
DEPLOYED_STATUS = 'activated_pending_business_readback'
READBACK_MODES = ('triggered', 'awaited')
# The publication a deployment readback accepted; natural acceptance judges a later one.
READBACK_RECORD = 'deployment-readback-v1.json'
READBACK_RECORD_SCHEMA = 'pulse_stats_deployment_readback/v1'
# A waiting readback reports at least this often, so a long cycle shows progress.
WAIT_PROGRESS_SECONDS = 60
# Natural acceptance fails when no later publication has passed this long after
# the deployment readback accepted its own.
NATURAL_DEADLINE = 70 * 60
# A round writes its dashboard before it completes and issues the receipt; a
# pull between the two brings the dashboard alone, and the receipt follows with
# the next pull. Natural acceptance waits this long for it and for nothing else:
# one round (20-70 seconds) and one pull (120 seconds), with a margin.
NATURAL_RECEIPT_WAIT = 5 * 60


class Pending(Exception):
    """Natural acceptance has no scheduled publication to judge yet."""


def verify_original_queries(document, frozen_for, catalog):
    """Each published view is the original query at its watermark, report digest included.

    `frozen_for(query, canonical_order)` answers that query over the frozen
    ledger. The full engine lists rows in its preparation order; the
    incremental engine (refresh.json incremental.views=on) in entity order,
    which is the same query read with canonical_order. Either must match exactly.
    """
    from pulse_compute_cost.stats_dashboard import project_cost
    for view in document['views']:
        q=dict(view['query']);q['group_by']=tuple(q['group_by']);q['work_items']=tuple(q['work_items'])
        witness=retained_catalog_witness(view,catalog)
        raw=frozen_for(q).query(CollaborationQuery(**q),catalog=catalog['catalog'],catalog_observed_at=witness)
        if raw['report_sha256']!=view['report_sha256']:
            raw=frozen_for(q,True).query(CollaborationQuery(**q),catalog=catalog['catalog'],catalog_observed_at=witness)
        if raw['report_sha256']!=view['report_sha256'] or project_cost(raw['summary']['cost'])!=view['summary']['cost']:
            raise AssertionError('original query and publisher differ')
        if raw['summary']['usage']['tokens']!=view['summary']['usage']['tokens']:
            raise AssertionError('publisher Token facts differ')
        if [(g['key'],project_cost(g['cost'])) for g in raw['groups'] if view['dimension']!='activity' or g['usage']['event_count']>0]!=[(g['key'],g['cost']) for g in view['groups']]:
            raise AssertionError('published groups differ from query')


def at(value):return datetime.fromisoformat(value.replace('Z','+00:00'))


def matrix(document):
    return {(v['period'],v['dimension']):(v['watermark'],v['report_sha256'],
            v['summary']['cost'].get('machine_cash_usd'),v['summary']['cost'].get('partial_machine_cash_usd'),
            [(g['key'],g['cost'].get('machine_cash_usd'),g['cost'].get('partial_machine_cash_usd'),g.get('usage')) for g in v['groups']],v['summary'].get('usage'))
            for v in document.get('views',[])}


def installed_deployer():
    spec=importlib.util.spec_from_file_location('deployer',ROOT/'Stats/deploy.py')
    deployer=importlib.util.module_from_spec(spec);spec.loader.exec_module(deployer)
    return deployer


def restart_installed(revision):
    deployer=installed_deployer()
    app=Path('/Applications/PulseStats.app');deployer.validate_app(app,revision)
    deployer.stop_installed_app(app)
    deployer.start_installed_app(app)


def app_dashboard(cache):
    """The App cache's cost carrier, expanded when it arrived in the snapshot's gzip form."""
    return expand_transport_cost_dashboard(cache.get('cost_dashboard') or {})


def first_publication_requires_refresh(accepted, already_refreshed, cache, document):
    return not accepted and not already_refreshed and matrix(app_dashboard(cache))!=matrix(document)


def publication_committed(document, receipt):
    """The receipt is written only after the cycle's publication completes.

    The ownermac reader consumes the local publication; a configured remote
    destination must also have returned. A preceding success, a different
    revision, or an incomplete publication may not trigger an App restart.
    Missing receipt is not treated as zero latency.
    """
    try:
        return (receipt['source_revision']==document['source_revision']
                and receipt['destination'] in ('published','not_configured')
                and at(receipt['generated_at'])>=at(document['generated_at']))
    except (KeyError,TypeError,ValueError):
        return False


def installed_receipt(state, remote):
    """The publication receipt this node holds, or None.

    A publisher writes it to its own file when a round completes a publication.
    A reader of a remote publisher gets it inside the pulled cycle status,
    where the publisher's bundle carries it.
    """
    try:
        if remote:
            return json.loads((state/'cost-refresh-status-v1.json').read_text())['publication']
        return json.loads((state/PUBLICATION_RECEIPT).read_text())
    except (OSError,ValueError,KeyError,TypeError):
        return None


def publication_receipt(document, receipt):
    """``receipt`` when it is the publisher's receipt for exactly this dashboard, else None.

    It counts only when it names this dashboard's generation time, document
    digest and release, and the round that generated it. What the publisher's
    latest round did says nothing about this dashboard.
    """
    try:
        if (receipt['schema']==PUBLICATION_RECEIPT_SCHEMA
                and receipt['sha256']==document['sha256']
                and receipt['generated_at']==document['generated_at']
                and receipt['source_revision']==document['source_revision']
                and isinstance(receipt['engine'],str)
                and at(receipt['round_started_at'])<=at(document['generated_at'])<=at(receipt['completed_at'])):
            return receipt
    except (KeyError,TypeError,ValueError,AttributeError):
        pass
    return None


def verify_receipt_binding(document, receipt):
    """The installed dashboard is, digest for digest, the one the receipt was issued for."""
    if digest({k:v for k,v in document.items() if k!='sha256'})!=document['sha256']:
        raise AssertionError('installed publication differs from its document digest')
    if receipt['views']!=[{'period':v['period'],'dimension':v['dimension'],'watermark':v['watermark'],
                           'report_sha256':v['report_sha256']} for v in document['views']]:
        raise AssertionError('installed views differ from the publisher receipt')


def verify_meter_views(document):
    """Each installed view still carries the content its pulse_meter engine digested.

    With ``verify_receipt_binding`` this shows the dashboard is the one that
    release's engine computed at that watermark and its round completed, and
    that transport, pull and install changed nothing. It is a consistency
    check, not a recomputation: the central database is on the publisher and
    keeps no past watermark, and this deployment check does not judge the
    calculation. The digests are SHA-256, not signatures.
    """
    from pulse_meter.publish import report_digest
    for view in document['views']:
        if report_digest(view)!=view['report_sha256']:
            raise AssertionError('installed view differs from its report digest')


def completed_deployment(state, revision):
    """The identity of the completed deployment of ``revision`` that deployment.json records.

    The deployment readback and natural acceptance belong to one deployment:
    the one that completed with exactly the readers being read back. Any other
    record (none, unfinished, failed, another revision) is not theirs to judge.
    """
    try:
        deployment=json.loads((state/'deployment.json').read_text())
        if deployment['status']==DEPLOYED_STATUS and deployment['revision']==revision and at(deployment['completed_at']).tzinfo:
            return {'revision':deployment['revision'],'completed_at':deployment['completed_at']}
    except (OSError,ValueError,KeyError,TypeError,AttributeError):
        pass
    raise AssertionError('deployment.json records no completed deployment of the revision being read back')


def record_deployment_readback(state, revision, mode, deployment, report):
    """Keep which publication this deployment's readback accepted, for natural acceptance.

    Only a deployment readback (``READBACK_MODES``) writes it, and only for
    the deployment it began with: another deployment recorded meanwhile, or
    this one no longer completed, fails the readback and writes nothing.
    """
    if mode not in READBACK_MODES:
        raise AssertionError('only a deployment readback records the publication it accepted')
    if completed_deployment(state,revision)!=deployment:
        raise AssertionError('the deployment changed during its readback; the accepted publication is not recorded')
    record={'schema':READBACK_RECORD_SCHEMA,'deployment':deployment,'reader_revision':revision,'mode':mode,
            'accepted_at':report['observed_at'],
            'publication':{'generated_at':report['generated_at'],'sha256':report['publication_sha256'],
                           'publisher_revision':report['publisher_revision'],'engine':report['publisher_engine'],
                           **(report['publisher_round'] or {'round_started_at':None,'completed_at':None})}}
    pending=state/('.'+READBACK_RECORD+'.pending')
    with os.fdopen(os.open(pending,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600),'w') as out:
        json.dump(record,out,sort_keys=True);out.write('\n')
    os.replace(pending,state/READBACK_RECORD)


def accepted_deployment_readback(state, revision, deployment):
    """The record of the publication this deployment's readback accepted.

    Natural acceptance cannot stand in for the readback: without the record a
    deployment readback wrote for this very deployment and revision there is
    nothing to judge a later publication against.
    """
    try:
        record=json.loads((state/READBACK_RECORD).read_text())
        if (record['schema']==READBACK_RECORD_SCHEMA and record['deployment']==deployment
                and record['reader_revision']==revision and record['mode'] in READBACK_MODES
                and at(record['accepted_at'])>=at(deployment['completed_at']) and at(record['publication']['generated_at'])):
            return record
    except (OSError,ValueError,KeyError,TypeError,AttributeError):
        pass
    raise AssertionError('the readback of this deployment accepted no publication; natural acceptance cannot replace it')


def later_publication(document, issued, baseline):
    """Whether this publication comes from a round after the one the deployment readback accepted."""
    if at(document['generated_at'])<=at(baseline['generated_at']):
        return False
    return issued is None or baseline.get('completed_at') is None or at(issued['round_started_at'])>=at(baseline['completed_at'])


def verify_activity_period(view, period):
    """Check observed activity; do not require every Agent to be active."""
    if period not in {'today', 'week'} or view.get('period') != period or view.get('dimension') != 'activity':
        raise AssertionError('the current '+period+' joint activity view is required')
    from pulse_compute_cost.source_layout import source_has_read_failure, source_has_pending_usage
    usage, cost = view['summary']['usage'], view['summary']['cost']
    groups = [g for g in view['groups'] if g['usage']['event_count'] > 0]
    missing = {key: sum(g['usage']['event_count'] for g in groups
                       if g['key'].get(key) in {None, '', 'unknown', 'unassigned', 'ambiguous'})
               for key in ('agent', 'wi', 'entrypoint', 'node', 'runtime', 'model')}
    unpriced_count = cost.get('unpriced_count', len(cost['unpriced']))
    if type(unpriced_count) is not int or unpriced_count < len(cost['unpriced']):
        raise AssertionError('invalid '+period+' complete unpriced count')
    if (sum(g['usage']['event_count'] for g in groups) != usage['event_count']
            or any(missing.values()) or unpriced_count
            or usage['time_unallocated_event_count'] or usage['conflicted_event_count']
            or 'execution_evidence_conflict' in cost['reasons']
            or any(source_has_read_failure(s) for s in usage['source_details'])):
        raise AssertionError('installed '+period+' activity is not reconciled: ' + json.dumps({'missing':missing,'unpriced':unpriced_count,
            'time_unallocated':usage['time_unallocated_event_count'],'conflicts':usage['conflicted_event_count'],
            'source_errors':[{k:s.get(k) for k in ('label','kind','status','reason','files_invalid')}
                             for s in usage['source_details'] if source_has_read_failure(s)]}))
    return {'period': period, 'events': usage['event_count'], 'missing': missing,
            'unpriced': 0, 'time_unallocated': 0, 'conflicts': 0, 'source_read_errors': 0,
            'pending_host_sources':sum(source_has_pending_usage(s) for s in usage['source_details'])}


def verify_weekly_activity(view):
    return verify_activity_period(view, 'week')

def verify_current_activity(today, week):
    if today.get('watermark') is None or today.get('watermark') != week.get('watermark'):
        raise AssertionError('today/week must share one publication watermark')
    results, errors = {}, {}
    for period, view in (('today', today), ('week', week)):
        try:
            results[period] = verify_activity_period(view, period)
        except AssertionError as exc:
            errors[period] = str(exc)
    if errors:
        raise AssertionError('current activity is not reconciled: '+json.dumps(errors))
    return results


def app_cache_difference(cache, document, quota, cc_quota, now):
    """The first way the App cache differs from this publication, or None."""
    if matrix(app_dashboard(cache))!=matrix(document):
        return 'same_published_query_in_app_cache'
    metrics={m['id']:m for m in cache['metrics']}
    if any(metrics.get(m['id'],{}).get('value')!=m['value'] for m in usage_metrics(document,now=now)):
        return 'same_token_projection_in_app_cache'
    if metrics.get('relay.codex.used_percent',{}).get('value')!=quota['weekly']['used_percent']:
        return 'same_account_quota_in_app_cache'
    if metrics.get('relay.codex.resets_at',{}).get('value')!=quota['weekly']['resets_at']:
        return 'same_quota_reset_in_app_cache'
    # CC quota exists only after a real CC turn: absent locally means absent in the App, never 0.
    if metrics.get('relay.cc.used_percent',{}).get('value')!=(cc_quota['weekly']['used_percent'] if cc_quota else None):
        return 'same_cc_quota_in_app_cache'
    if any(k.startswith(('billing.','usage.mtd.','compute_cost.shadow.')) for k in metrics):
        raise AssertionError('obsolete billing projection remains')
    return None


def verify(revision, *, observations=2, timeout=None, required_wi=None, require_actors=False,
           publisher_revision=None, trigger=False, natural=False):
    """Read back the installed publisher, its publication and the App.

    ``trigger`` is the deployment readback: it belongs to the completed
    deployment of ``revision`` that deployment.json records and accepts only a
    publication made after it began. A node that publishes for itself starts
    its registered publisher once (``triggered``). A node naming a remote
    publisher cannot start it: the local job only collects, and the publisher
    publishes on its own timer, so the readback awaits the next round that
    publisher started after this readback began and completed (``awaited``),
    within that publisher's own cadence. When it passes, and that deployment
    is still the recorded one, it records the publication it accepted; no
    other mode writes that record.
    ``natural`` judges once, without waiting for a publication or restarting
    the App: a publication from a round after the one this deployment's
    readback accepted must exist and pass the same publication checks; none
    yet is Pending. It waits only, briefly, for the receipt of a dashboard
    whose round is still ending.
    A remote publisher's ledger publication fails every mode at once.
    """
    home=Path.home();state=home/'.local/state/pulse/stats';started=time.monotonic()
    accepted=[];restarted=False;refreshed_for=None;last_wait=None;last_report=started
    # The publisher, not the deployed reader, stamps the publication: a node
    # naming a remote publisher shows that peer's release, else its own.
    config=json.loads((state/'refresh.json').read_text())
    remote=config.get('publisher') is not None
    publisher_revision=publisher_revision or installed_deployer().publisher_revision(config) or revision
    observations=1 if natural else observations
    mode='natural' if natural else ('awaited' if remote else 'triggered') if trigger else 'scheduled'
    if timeout is None:
        timeout={'awaited':AWAITED_READBACK_TIMEOUT,'triggered':TRIGGERED_READBACK_TIMEOUT}.get(mode,DEFAULT_READBACK_TIMEOUT)
    threshold=baseline=deployment=None
    if natural:
        readback=accepted_deployment_readback(state,revision,completed_deployment(state,revision))
        baseline=readback['publication']
    elif trigger:
        deployment=completed_deployment(state,revision)
        threshold=datetime.now(timezone.utc)
        if at(deployment['completed_at'])>threshold:
            raise AssertionError('deployment.json records a completion later than this readback')
        if not remote:
            subprocess.run(['/bin/launchctl','kickstart',f'gui/{os.getuid()}/{PUBLISHER_LABEL}'],check=True,timeout=30)
    def wait(reason):
        nonlocal last_wait,last_report
        if natural:
            if reason=='publication_acknowledgement' and time.monotonic()-started<NATURAL_RECEIPT_WAIT:
                time.sleep(5);return
            if datetime.now(timezone.utc)>at(readback['accepted_at'])+timedelta(seconds=NATURAL_DEADLINE):
                raise AssertionError('no accepted publication after the one the deployment readback accepted: '+reason)
            raise Pending(reason)
        now=time.monotonic()
        if last_wait!=reason or now-last_report>=WAIT_PROGRESS_SECONDS:
            print(json.dumps({'awaiting':reason,'waited_seconds':round(now-started),'limit_seconds':timeout}),flush=True)
            last_wait=reason;last_report=now
        time.sleep(5)
    while time.monotonic()-started<timeout:
        now=datetime.now(timezone.utc)
        document=load_cost_dashboard(state/'cost-dashboard-v1.json',now=now)
        quota,reason=load_quota(state/'codex-quota-v1.json',now)
        expected_views={(period,'activity') for period in ('today','week','month')}
        if document.get('source_revision')!=publisher_revision or {(v['period'],v['dimension']) for v in document['views']} != expected_views or not quota:
            wait('fresh_installed_revision_and_account_quota');continue
        # Every publisher of this release issues a receipt for each completed publication.
        issued=publication_receipt(document,installed_receipt(state,remote))
        if issued is None:
            # This node's own publisher may be an earlier release that only writes
            # last-refresh.json; a remote publisher is known by its receipt alone.
            try: receipt={} if remote else json.loads((state/'last-refresh.json').read_text())
            except (OSError,ValueError): receipt={}
            if not publication_committed(document,receipt):
                wait('publication_acknowledgement');continue
        engine=issued['engine'] if issued else LEDGER_ENGINE
        if engine not in (METER_ENGINE,LEDGER_ENGINE):
            raise AssertionError('publication receipt names an engine this verifier cannot check')
        if remote and engine==LEDGER_ENGINE:
            raise AssertionError(REMOTE_LEDGER_UNSUPPORTED)
        if engine==METER_ENGINE and (required_wi or require_actors):
            raise AssertionError('required WI and actor checks query the ledger; a pulse_meter publication cannot answer them')
        generated=document['generated_at']
        if threshold is not None and at(generated)<threshold:
            wait('publication_after_deployment');continue
        # An awaited round began after this readback did: a cycle already
        # running when it began is not the deployment's own.
        if mode=='awaited' and at(issued['round_started_at'])<threshold:
            wait('publisher_round_after_readback_began');continue
        if natural and not later_publication(document,issued,baseline):
            wait('publication_after_deployment_readback');continue
        if require_actors:
            activation=json.loads((state/'actor-activation.json').read_bytes())
            if activation['revision']!=revision or activation['status']!='active_pending_consumer_readback':
                raise AssertionError('actor source activation is incomplete')
            if at(generated)<at(activation['observed_at']):
                wait('first_publication_after_actor_activation');continue
        if any(r['generated_at']==generated for r in accepted):
            wait('next_natural_publication');continue
        cc_quota,_=load_cc_quota(state/'cc-quota-v1.json',now)
        cache=None
        if not natural:
            if accepted and not restarted:
                if (at(generated)-at(accepted[0]['generated_at'])).total_seconds()<600:
                    wait('next_scheduled_publication_not_manual_retry');continue
                restart_installed(revision)
                restarted=True;wait('restarted_consumer');continue
            cache=json.loads((home/'Library/Application Support/PulseStats/snapshot-v2.json').read_text())
            # Once per publication: a publisher on a two-minute cadence can replace
            # the dashboard between the restart and the App's read.
            if first_publication_requires_refresh(accepted,refreshed_for==generated,cache,document):
                restart_installed(revision);refreshed_for=generated
                print(json.dumps({'first_committed_publication_refresh':True,'generated_at':generated,'revision':revision}),flush=True)
                wait('initial_consumer_refresh');continue
            difference=app_cache_difference(cache,document,quota,cc_quota,now)
            if difference:
                wait(difference);continue
        if issued is not None:
            verify_receipt_binding(document,issued)
        if engine==METER_ENGINE:
            verify_meter_views(document)
        else:
            registry=json.loads((home/'.local/state/pulse/compute-cost/sources.json').read_text())
            frozen_ledger=publisher_ledger(registry)
            from pulse_compute_cost.catalog_source import resolve_catalog_path, load_catalog_snapshot
            # The publisher binds registry tenants to Agents; the original query
            # must too, or every tenant-keyed group differs.
            agent_tenants=None
            if "tenant_context.v1" in registry.get("required_receipt_features", []):
                from pulse_compute_cost.agent_tenants import load_agent_tenants
                agent_tenants=load_agent_tenants(registry)
            frozen_queries = {}
            def frozen_for(query, canonical_order=False):
                # The incremental engine (refresh.json incremental.views=on) lists rows in
                # entity order: the same original query read in canonical order.
                key = (query.get('as_of'), query.get('watermark'), canonical_order)
                if key not in frozen_queries:
                    frozen_queries[key] = CollaborationQuerySession(frozen_ledger.receipt_snapshot(
                        as_of=key[0], watermark=key[1]), agent_tenants=agent_tenants, canonical_order=canonical_order)
                return frozen_queries[key]
            catalog=load_catalog_snapshot(resolve_catalog_path(registry=registry,
                registry_path=home/'.local/state/pulse/compute-cost/sources.json'))
            if catalog is None:
                raise AssertionError('installed publication price evidence is unavailable')
            verify_original_queries(document, frozen_for, catalog)
        today=next(v for v in document['views'] if v['period']=='today' and v['dimension']=='activity')
        week=next(v for v in document['views'] if v['period']=='week' and v['dimension']=='activity')
        period_acceptance=verify_current_activity(today,week) if require_actors else None
        weekly_acceptance=period_acceptance['week'] if period_acceptance else None
        business = None
        if required_wi:
            q = dict(week['query']); q['group_by']=('agent',); q['work_items']=(required_wi,)
            raw=frozen_for(q).query(CollaborationQuery(**q),catalog=catalog['catalog'],catalog_observed_at=catalog['retrieved_at'])
            usage=raw['summary']['usage']; cost=raw['summary']['cost']
            if (usage['event_count']<=0 or usage['unassigned_event_count']!=0
                    or (cost['machine_cash_usd'] is None and cost['partial_machine_cash_usd'] is None)
                    or 'join_conflict' in cost['reasons']):
                raise AssertionError('required live WI still lacks reconciled attributed cost')
            for label in ('ownermac.runtime.pi','tcloud.runtime.pi'):
                sources=[r for r in usage['source_details'] if r['label']==label]
                if len(sources)!=1 or sources[0]['files_invalid'] or sources[0]['status'] in {'partial','unreachable'}:
                    raise AssertionError('an agreed native runtime source is missing or invalid')
            business={'wi':required_wi,'events':usage['event_count'],'tokens':usage['known_total_tokens'],
                'last_usage_at':usage['last_usage_at'],'amount':cost['machine_cash_usd'] or cost['partial_machine_cash_usd'],
                'agents':[g['key']['agent'] for g in raw['groups'] if g['usage']['event_count']]}
            if business['agents']!=['pulse']:
                raise AssertionError('required WI executor attribution differs')
        identities = None
        if require_actors:
            q=dict(week['query']); q['group_by']=('agent','node','runtime','model','entrypoint'); q['work_items']=()
            raw=frozen_for(q).query(CollaborationQuery(**q),catalog=catalog['catalog'],catalog_observed_at=catalog['retrieved_at'])
            identities=[{'key':g['key'],'events':g['usage']['event_count'],
                'amount':g['cost']['machine_cash_usd'] or g['cost']['partial_machine_cash_usd'],
                'wi_unlinked':g['usage']['wi_unassigned_event_count']} for g in raw['groups'] if g['usage']['event_count']]
            expected={('pulse','ownermac','codex'),('pulse','tcloud','pi'),('aki','tcloud','pi')}
            actual={(r['key']['agent'],r['key']['node'],r['key']['runtime']) for r in identities}
            if not expected<=actual:
                print(json.dumps({'actor_groups':identities}),flush=True)
                raise AssertionError('one of the three actual Agent/node/runtime routes is not identified')
            if not any(r['key']['agent']=='pulse' and r['key']['node']=='ownermac' and r['key']['runtime']=='codex' and r['key']['entrypoint']=='codex_app' for r in identities):
                raise AssertionError('Local Pulse Codex App entrypoint is still unrecognized')
        report={'observed_at':now.isoformat(),'generated_at':generated,'revision':revision,
                'watermark':today['watermark'],'events':today['summary']['usage']['event_count'],
                'tokens':today['summary']['usage']['tokens'],'partial_usd':today['summary']['cost']['partial_machine_cash_usd'],
                'quota_percent':quota['weekly']['used_percent'],'quota_observed_at':quota['observed_at'],
                'cc_quota_percent':cc_quota['weekly']['used_percent'] if cc_quota else None,
                'cc_quota_observed_at':cc_quota['observed_at'] if cc_quota else None,
                'publisher_revision':publisher_revision,'remote_publisher':config.get('publisher'),'natural':natural,
                'publication_sha256':document['sha256'],'publisher_engine':engine,
                'publisher_round':{k:issued[k] for k in ('round_started_at','completed_at')} if issued else None,
                # A ledger publication is recomputed; a pulse_meter one is only checked against its receipt.
                'publication_evidence':'publisher_receipt_consistency' if engine==METER_ENGINE else 'original_query_recomputed',
                'calculation_recomputed':engine==LEDGER_ENGINE,
                'query_publication_cache_parity':not natural and engine==LEDGER_ENGINE,
                'publication_cache_parity':not natural,'after_app_restart':restarted,
                'weekly_acceptance':weekly_acceptance,
                'today_acceptance':period_acceptance['today'] if period_acceptance else None,
                'open_incidents':cache['overall']['open_incident_count'] if cache else None,
                'coverage':today['summary']['usage']['source_coverage'],'required_business':business,
                'actor_groups':identities,'agent_unidentified':today['summary']['usage']['agent_unassigned_event_count'],
                'wi_unlinked':today['summary']['usage']['wi_unassigned_event_count']}
        accepted.append(report);print(json.dumps(report),flush=True)
        if len(accepted)>=observations:
            if mode in READBACK_MODES:
                record_deployment_readback(state,revision,mode,deployment,report)
            print(json.dumps({'installed_consumer_verified':True,'mode':mode,'publications':len(accepted),
                              'app_restart_verified':restarted,'whole_platform_coverage_not_inferred':True}),flush=True)
            return
        wait('next_natural_publication')
    raise TimeoutError('installed consumer did not converge: '+str(last_wait))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--revision',required=True)
    parser.add_argument('--observations',type=int,default=2)
    parser.add_argument('--timeout',type=int,help='seconds to wait; by default the budget of the mode and publisher')
    parser.add_argument('--required-wi')
    parser.add_argument('--require-actors',action='store_true')
    parser.add_argument('--publisher-revision',help='override the publisher revision otherwise read from refresh.json')
    mode=parser.add_mutually_exclusive_group()
    mode.add_argument('--trigger',action='store_true',help='accept only a publication made after this readback began: start this node\'s publisher, or await the next round of a remote one')
    mode.add_argument('--natural',action='store_true',help='judge once whether a publication after the one the deployment readback accepted passes the publication checks')
    a=parser.parse_args()
    try:
        verify(a.revision,observations=a.observations,timeout=a.timeout,required_wi=a.required_wi,require_actors=a.require_actors,
               publisher_revision=a.publisher_revision,trigger=a.trigger,natural=a.natural)
    except Pending as pending:
        print(json.dumps({'natural_acceptance':'pending','reason':str(pending)}),flush=True)
