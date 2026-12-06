import { afterEach, describe, expect, it, vi } from 'vitest';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createMaintenanceBarrier, type MaintenanceBarrier } from '../src/maintenance-barrier.js';
import { createSwitchBarrierStore, switchBarrierPath } from '../src/switch-barrier.js';
import { startRelayHttpServer } from '../src/http-server.js';
import type { ConversationRuntimeManager } from '../src/conversation-runtime.js';
import type { Router } from '../src/router.js';
import type { Scheduler } from '../src/types.js';

const paths:string[]=[];
afterEach(()=>{vi.useRealTimers();for(const path of paths.splice(0))rmSync(path,{recursive:true,force:true});});
function directory(){const path=mkdtempSync(join(tmpdir(),'maintenance-custody-'));paths.push(path);return path;}
const claim={holder:'test@ownermac',transaction:'custody-test',token:'x'.repeat(40),leaseMs:60_000};

describe('maintenance turn custody',()=>{
  it('advertises custody only with runtime wiring, freezes before strict preparation, and retries under the same token',async()=>{
    expect(createMaintenanceBarrier().status().capabilities).toBeUndefined();
    let failing=true,owners=1,frozen=false;
    let barrier:MaintenanceBarrier;
    const prepare=vi.fn(()=>{expect(barrier.isHeld()).toBe(true);frozen=true;if(failing)throw new Error('ENOSPC');owners=0;});
    const release=vi.fn(()=>{frozen=false;});
    barrier=createMaintenanceBarrier(Date.now,{recordTurn:()=>true,custody:{prepare,unsecured:()=>owners,release}});
    expect(barrier.status()).toMatchObject({capabilities:['maintenance-hold/1','turn-custody/1'],blocking:false});
    expect(barrier.status().custody).toBeUndefined();
    const held=barrier.hold(60_000);if(!held.ok)throw new Error('hold refused');
    expect(frozen).toBe(true);expect(held.status).toMatchObject({held:true,unsecured:1,custody:{confirmed:false}});
    const receipt=vi.fn();
    const late=barrier.admit('u:a','cc',{type:'human',content:'after hold'},{seq:10,owned:true,accepted:receipt});
    expect(receipt).not.toHaveBeenCalled();
    expect(barrier.status().queued).toHaveLength(1);
    expect(barrier.hold(60_000,'wrong')).toMatchObject({ok:false,error:'held_by_another'});expect(prepare).toHaveBeenCalledOnce();
    failing=false;
    const renewed=barrier.hold(60_000,held.token);
    expect(renewed).toMatchObject({ok:true,token:held.token,status:{custody:{confirmed:true}}});
    expect(renewed.status.unsecured).toBeUndefined();expect(prepare).toHaveBeenCalledTimes(2);
    barrier.release(held.token);await late;
    expect(release).toHaveBeenCalledOnce();expect(frozen).toBe(false);expect(barrier.status().custody).toBeUndefined();
  });

  it('aggregates barrier and runtime owners and keeps a new strict-write failure unconfirmed',()=>{
    let writable=false,owners=2;
    const barrier=createMaintenanceBarrier(Date.now,{recordTurn:()=>writable,
      custody:{prepare:()=>{},unsecured:()=>owners,release:()=>{}}});
    const startup=barrier.startupResume();
    void barrier.admit('u:a','cc',{type:'human',content:'sole copy'});
    const held=barrier.hold(60_000);if(!held.ok)throw new Error('hold refused');
    expect(barrier.status()).toMatchObject({unsecured:3,custody:{confirmed:false}});
    owners=0;barrier.hold(60_000,held.token);
    expect(barrier.status()).toMatchObject({unsecured:1,custody:{confirmed:false}});
    writable=true;owners=2;barrier.hold(60_000,held.token);
    expect(barrier.status()).toMatchObject({unsecured:2,custody:{confirmed:false}});
    startup(()=>{});barrier.release(held.token);
    expect(barrier.status().unsecured).toBe(2);
  });

  it('keeps unknown and asynchronous preparation unsafe rather than claiming confirmation',()=>{
    const barrier=createMaintenanceBarrier(Date.now,{custody:{prepare:(()=>Promise.reject(new Error('late failure'))) as ()=>void,
      unsecured:()=>0,release:()=>{}}});
    const held=barrier.hold(60_000);if(!held.ok)throw new Error('hold refused');
    expect(held.status).toMatchObject({held:true,unsecured:1,custody:{confirmed:false}});
    barrier.release(held.token);expect(barrier.status().unsecured).toBe(1);
    const unknown=createMaintenanceBarrier(Date.now,{custody:{prepare:()=>{throw undefined;},unsecured:()=>0,release:()=>{}}});
    const unknownHold=unknown.hold(60_000);if(!unknownHold.ok)throw new Error('hold refused');
    expect(unknownHold.status).toMatchObject({unsecured:1,custody:{confirmed:false}});unknown.release(unknownHold.token);
  });

  it('requires synchronous control preparation before replacing the old epoch',async()=>{
    const barrier=createMaintenanceBarrier(),old=barrier.beginRecoveryControl('u:a');await old.finish('ready');
    expect(()=>barrier.beginRecoveryControl('u:a',()=>{throw new Error('strict failed');})).toThrow('strict failed');
    expect(old.isCurrent()).toBe(true);
    expect(()=>barrier.beginRecoveryControl('u:a',(()=>Promise.resolve()) as ()=>void)).toThrow('control_prepare_must_be_synchronous');
    expect(old.isCurrent()).toBe(true);
    const current=barrier.beginRecoveryControl('u:a',()=>{});expect(old.isCurrent()).toBe(false);await current.finish('ready');
  });

  it('releases runtime freezing only after every real hold is gone, including expiry',async()=>{
    vi.useFakeTimers();
    const store=createSwitchBarrierStore(switchBarrierPath(directory())),release=vi.fn();
    const barrier=createMaintenanceBarrier(Date.now,{switchBarrier:store,custody:{prepare:()=>{},unsecured:()=>0,release}});
    try{
      const held=barrier.hold(1_000);if(!held.ok)throw new Error('hold refused');
      expect(barrier.acquireSwitch(claim).ok).toBe(true);
      await vi.advanceTimersByTimeAsync(1_000);expect(release).not.toHaveBeenCalled();
      expect(barrier.status()).toMatchObject({held:false,blocking:true,custody:{confirmed:true}});
      store.release(claim);expect(release).toHaveBeenCalledOnce();
      store.release(claim);expect(release).toHaveBeenCalledOnce();
      const next=barrier.hold(1_000);if(!next.ok)throw new Error('hold refused');
      await vi.advanceTimersByTimeAsync(1_000);expect(release).toHaveBeenCalledTimes(2);
      expect(barrier.status().custody).toBeUndefined();
    }finally{store.dispose();}
  });

  it('does not invalidate an epoch before shutdown custody succeeds and preserves its existing owner for retry',async()=>{
    let failing=true;
    const saved:string[]=[];
    const barrier=createMaintenanceBarrier(Date.now,{custody:{prepare:()=>{if(failing)throw new Error('strict failed');},unsecured:()=>0,release:()=>{}}});
    const ticket=barrier.beginRecoveryControl('u:a');await ticket.finish('ready');
    barrier.startupResume();
    void barrier.admit('u:a','cc',{type:'human',content:'old copy'});
    const sink=(turn:{message:{content?:unknown}})=>{saved.push(String(turn.message.content));};
    expect(()=>barrier.close(sink)).toThrow('turn_custody_unconfirmed');
    expect(ticket.isCurrent()).toBe(true);expect(barrier.status()).toMatchObject({unsecured:1,custody:{confirmed:false}});
    failing=false;barrier.close(sink);expect(ticket.isCurrent()).toBe(false);
    const receipt=vi.fn();
    await expect(barrier.admit('u:a','cc',{type:'human',content:'late copy'},{seq:10,accepted:receipt})).rejects.toThrow('turn_custody_not_accepted');
    void barrier.admit('u:a','cc',{type:'human',content:'journal copy'},{seq:11,owned:true,accepted:receipt});
    expect(receipt).not.toHaveBeenCalled();expect(saved).toEqual(['old copy']);
    expect(barrier.status().custody?.confirmed).toBe(true);expect(barrier.status().unsecured).toBeUndefined();
  });

  it('rejects new unowned arrivals after final confirmation before any writer or queue can claim them',async()=>{
    const writer=vi.fn(()=>{throw new Error('partial write must never happen');}),receipt=vi.fn();
    const barrier=createMaintenanceBarrier(Date.now,{recordTurn:writer,custody:{prepare:()=>{},unsecured:()=>0,release:()=>{}}});
    const held=barrier.hold(60_000);if(!held.ok)throw new Error('hold refused');
    expect(held.status.custody?.confirmed).toBe(true);
    await expect(barrier.admit('u:a','cc',{type:'human',content:'unowned'},{seq:50,accepted:receipt})).rejects.toThrow('turn_custody_not_accepted');
    expect(writer).not.toHaveBeenCalled();expect(receipt).not.toHaveBeenCalled();expect(barrier.status().queued).toEqual([]);
    const upstream={seq:51,owned:true,accepted:receipt};
    const owned=barrier.admit('u:a','cc',{type:'human',content:'journal'},upstream);
    expect(writer).not.toHaveBeenCalled();expect(receipt).not.toHaveBeenCalled();
    expect(barrier.status()).toMatchObject({custody:{confirmed:true},queued:[{tenantId:'u:a',runtime:'cc'}]});
    barrier.release(held.token);await owned;expect(receipt).not.toHaveBeenCalled();
    upstream.accepted();expect(receipt).toHaveBeenCalledOnce();
  });

  it.each(['release','expiry'] as const)('keeps a pre-existing uncertain owner frozen after %s until the same sequence is strict',async mode=>{
    vi.useFakeTimers();let writable=false,dispatched=false;
    const writer=vi.fn(()=>writable),barrier=createMaintenanceBarrier(Date.now,{recordTurn:writer,custody:{prepare:()=>{},unsecured:()=>0,release:()=>{}}});
    const startup=barrier.startupResume();
    const old=barrier.admit('u:a','cc',{type:'human',content:'old owner'},{seq:50,accepted:()=>{}}).then(()=>{dispatched=true;});
    const held=barrier.hold(1_000);if(!held.ok)throw new Error('hold refused');startup(()=>{});
    if(mode==='release')barrier.release(held.token);else await vi.advanceTimersByTimeAsync(1_000);
    await Promise.resolve();expect(dispatched).toBe(false);expect(barrier.status().unsecured).toBe(1);
    writable=true;const retry=barrier.hold(1_000);if(!retry.ok)throw new Error('hold refused');
    expect(writer.mock.calls.every(([turn])=>turn.seq===50)).toBe(true);
    barrier.release(retry.token);await old;expect(dispatched).toBe(true);expect(barrier.status().unsecured).toBeUndefined();
  });

  it('returns a held token on failed HTTP preparation, then confirms a short renewal and a switch recovery',async()=>{
    const dir=directory(),store=createSwitchBarrierStore(switchBarrierPath(dir));
    let failing=true,busy=false;
    const prepare=vi.fn(()=>{if(failing)throw new Error('disk unavailable');});
    const barrier=createMaintenanceBarrier(Date.now,{switchBarrier:store,custody:{prepare,unsecured:()=>failing?1:0,release:()=>{}}});
    const prior=process.env['RELAY_INTERNAL_TOKEN'];process.env['RELAY_INTERNAL_TOKEN']='custody-secret';
    const server=await startRelayHttpServer({router:{} as Router,configPath:join(dir,'relay.json'),startedAtMs:Date.now(),maintenance:barrier,
      runtimeManager:{getStatus:()=>busy?[{tenantId:'u:a',state:'busy',runtime:'cc'}]:[]} as unknown as ConversationRuntimeManager,
      scheduler:{getRunningJobIds:()=>[]} as unknown as Scheduler},0);
    const call=async(path:string,body:unknown)=>{
      const response=await fetch(`http://127.0.0.1:${server.port}/internal/maintenance${path}`,{method:'POST',
        headers:{'x-relay-token':'custody-secret','content-type':'application/json'},body:JSON.stringify(body)});
      return {code:response.status,body:await response.json() as Record<string,any>};
    };
    try{
      const held=await call('/hold',{ttlMs:60_000});
      expect(held).toMatchObject({code:200,body:{ok:true,token:expect.any(String),maintenance:{held:true,unsecured:1,custody:{confirmed:false}},status:{safeToRestart:false}}});
      failing=false;
      const renewed=await call('/hold',{ttlMs:60_000,token:held.body.token});
      expect(renewed).toMatchObject({code:200,body:{ok:true,token:held.body.token,status:{safeToRestart:true,maintenance:{custody:{confirmed:true}}}}});
      busy=true;
      expect(await call('/hold',{ttlMs:60_000,token:held.body.token})).toMatchObject({body:{status:{safeToRestart:false,maintenance:{custody:{confirmed:true}}}}});
      busy=false;await call('/release',{token:held.body.token});
      failing=true;
      expect(await call('/switch/acquire',claim)).toMatchObject({code:409,body:{error:'pending_unsecured',switch:{state:'held'},status:{maintenance:{custody:{confirmed:false}},safeToRestart:false}}});
      failing=false;
      expect(await call('/switch/renew',claim)).toMatchObject({code:200,body:{ok:true,status:{safeToRestart:true,maintenance:{custody:{confirmed:true}}}}});
    }finally{
      await server.stop();store.dispose();if(prior===undefined)delete process.env['RELAY_INTERNAL_TOKEN'];else process.env['RELAY_INTERNAL_TOKEN']=prior;
    }
  });
});


it('does not mutate control custody after a hard hold has confirmed its snapshot',()=>{
  const prepare=vi.fn(),barrier=createMaintenanceBarrier(Date.now,{custody:{prepare,unsecured:()=>0,release:()=>{}}});
  const held=barrier.hold(60_000);if(!held.ok)throw new Error('hold refused');const beforeCommit=vi.fn();
  expect(held.status.custody?.confirmed).toBe(true);expect(()=>barrier.beginRecoveryControl('key',beforeCommit)).toThrow('maintenance_in_progress');
  expect(beforeCommit).not.toHaveBeenCalled();expect(barrier.status().custody?.confirmed).toBe(true);barrier.release(held.token);
});

it('uses a transient custody plan only when a canonical plan is absent',async()=>{
  const barrier=createMaintenanceBarrier(),fallback=vi.fn(async(ticket:import('../src/types.js').RecoveryTicket)=>{
    expect(ticket.canSubmit()).toBe(true);await barrier.waitForRecovery('key:missing',ticket);
  });
  await barrier.retryRecovery('key:missing',fallback);expect(fallback).toHaveBeenCalledOnce();
  await expect(barrier.retryRecovery('key:missing')).rejects.toThrow('recovery_operation_unavailable');
  const canonical=vi.fn(async()=>{throw new Error('recovery_operation_unavailable');});
  barrier.registerRecovery('key:canonical',canonical,{isCurrent:()=>true});
  await expect(barrier.retryRecovery('key:canonical',fallback)).rejects.toThrow('recovery_operation_unavailable');
  expect(canonical).toHaveBeenCalledOnce();expect(fallback).toHaveBeenCalledOnce();
});

it('revokes a transient custody plan when a fresh canonical registration replaces it',async()=>{
  const barrier=createMaintenanceBarrier();let release!:()=>void,old!:import('../src/types.js').RecoveryTicket;
  const paused=new Promise<void>(resolve=>{release=resolve;});let lateSubmission=false;
  const original=barrier.retryRecovery('key:reload',async ticket=>{old=ticket;await paused;
    if(ticket.canSubmit())lateSubmission=true;
  });
  await vi.waitFor(()=>expect(old).toBeDefined());
  const replacement=vi.fn(async(ticket:import('../src/types.js').RecoveryTicket)=>{expect(ticket.canSubmit()).toBe(true);});
  barrier.registerRecovery('key:reload',replacement,{isCurrent:()=>true});
  await expect(original).rejects.toThrow('recovery_owner_replaced');expect(old.canSubmit()).toBe(false);
  release();await Promise.resolve();expect(lateSubmission).toBe(false);
  await barrier.runRecovery('key:reload');expect(replacement).toHaveBeenCalledOnce();
});
