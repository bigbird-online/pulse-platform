import {describe,it,expect,vi} from 'vitest';
import {mkdtempSync,writeFileSync,existsSync,chmodSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {adoptAgentRolloverRequests,agentRolloverRequestDir,readAgentRolloverRequests} from '../src/agent-rollover-request.js';
import type {StateManager,PersistedSession} from '../src/types.js';

const REF='b'.repeat(64);
function rig(overrides:Partial<PersistedSession>={},live:any={sessionId:'source',state:'ready'}){
  const dir=mkdtempSync(join(tmpdir(),'agent-rollover-'));
  const path=join(dir,REF+'.json');
  writeFileSync(path,JSON.stringify({schema:'harness.agent-rollover-request/v1',ref:REF,wi:'wi_fixture',
    request_id:'ask',tenant:'human:pulse',source:{},source_native_id:'source'}));
  chmodSync(path,0o600);
  const session:PersistedSession={poolKey:'human:pulse',agentId:'pulse',runtime:'cc',sessionId:'source',
    status:'active',lastActivity:1,turnCount:1,maxTurns:100,...overrides};
  const stateManager={getSession:(key:string)=>key==='human:pulse'?session:undefined} as unknown as StateManager;
  const runtime:{get:()=>any}={get:()=>live};
  return {dir,path,session,stateManager,runtime};
}

describe('Agent rollover requests left by the core',()=>{
  it('the notice directory sits beside the core human-input custody',()=>{
    expect(agentRolloverRequestDir({PULSE_CORE_HUMAN_INPUTS:'/tmp/host/human-inputs'} as NodeJS.ProcessEnv))
      .toBe('/tmp/host/native-session-handovers/agent-requests');
  });

  it('starts an idle current source once and retires the notice after the successor holds the WI',async()=>{
    const r=rig();
    const start=vi.fn(async()=>{r.session.nativeSessionHistory=[{sessionId:'source',runtime:'cc',rolloverRef:REF}];
      r.session.sessionId='target';return {};});
    expect(await adoptAgentRolloverRequests({dir:r.dir,stateManager:r.stateManager,runtime:r.runtime as any,start}))
      .toEqual([REF]);
    expect(start).toHaveBeenCalledWith({ref:REF,wi:'wi_fixture',tenant:'human:pulse',sourceNativeId:'source'});
    expect(existsSync(r.path)).toBe(false);
  });

  it('waits while the source turn is busy and while another rollover is pending',async()=>{
    const busy=rig({}, {sessionId:'source',state:'busy'});
    const start=vi.fn();
    await adoptAgentRolloverRequests({dir:busy.dir,stateManager:busy.stateManager,runtime:busy.runtime as any,start});
    const pending=rig({pendingNativeRollover:{ref:'c'.repeat(64),sourceSessionId:'source',runtime:'cc'}});
    await adoptAgentRolloverRequests({dir:pending.dir,stateManager:pending.stateManager,runtime:pending.runtime as any,start});
    expect(start).not.toHaveBeenCalled();
    expect(existsSync(busy.path)&&existsSync(pending.path)).toBe(true);
  });

  it.each([['no instance',undefined],['a dead instance',{sessionId:'source',state:'dead'}]])(
    'starts the rollover when a Relay restart leaves the idle persisted source with %s',async(_name,gone)=>{
    const r=rig();
    r.runtime.get=()=>gone;
    const start=vi.fn(async()=>({}));
    await adoptAgentRolloverRequests({dir:r.dir,stateManager:r.stateManager,runtime:r.runtime as any,start});
    await adoptAgentRolloverRequests({dir:r.dir,stateManager:r.stateManager,runtime:r.runtime as any,start});
    expect(start).toHaveBeenCalledWith({ref:REF,wi:'wi_fixture',tenant:'human:pulse',sourceNativeId:'source'});
    expect(existsSync(r.path)).toBe(true); // Kept until the successor holds the WI.
  });

  it('knows an agy source by the conversation the core named, live or saved, not by Relay\'s session ID',async()=>{
    const agy={runtime:'agy' as const,sessionId:'relay-s',agyConversation:{sessionId:'relay-s',conversationId:'source'}};
    const live=rig(agy,{runtime:'agy',sessionId:'relay-s',agyConversationId:'source',state:'idle'});
    const dormant=rig(agy,null);  // No instance.
    const stale=rig({...agy,sessionId:'relay-new'},null);
    const start=vi.fn(async()=>({}));
    for(const r of [live,dormant,stale])
      await adoptAgentRolloverRequests({dir:r.dir,stateManager:r.stateManager,runtime:r.runtime as any,start});
    expect(start).toHaveBeenCalledTimes(2);
    expect([live,dormant,stale].map(r=>existsSync(r.path))).toEqual([true,true,false]);
  });

  it('with no instance, a persisted session that names another source is retired without a start',async()=>{
    const r=rig({sessionId:'later'});
    r.runtime.get=()=>undefined;
    const start=vi.fn();
    await adoptAgentRolloverRequests({dir:r.dir,stateManager:r.stateManager,runtime:r.runtime as any,start});
    expect(start).not.toHaveBeenCalled();
    expect(existsSync(r.path)).toBe(false);
  });

  it('a notice for a conversation that already moved on is retired without a start',async()=>{
    const r=rig({sessionId:'later'},{sessionId:'later',state:'ready'});
    const start=vi.fn();
    await adoptAgentRolloverRequests({dir:r.dir,stateManager:r.stateManager,runtime:r.runtime as any,start});
    expect(start).not.toHaveBeenCalled();
    expect(existsSync(r.path)).toBe(false);
  });

  it('a failed start keeps the notice for the next pass, a refusal retires it',async()=>{
    const r=rig();
    await adoptAgentRolloverRequests({dir:r.dir,stateManager:r.stateManager,runtime:r.runtime as any,
      start:async()=>{throw new Error('native_rollover_source_busy');}});
    expect(existsSync(r.path)).toBe(true);
    await adoptAgentRolloverRequests({dir:r.dir,stateManager:r.stateManager,runtime:r.runtime as any,
      start:async()=>({retiredUnprepared:true})});
    expect(existsSync(r.path)).toBe(false);
  });

  it('ignores notices that are not private or not well formed',()=>{
    const r=rig();
    chmodSync(r.path,0o644);
    expect(readAgentRolloverRequests(r.dir)).toEqual([]);
  });

  it('waits while an unfinished /wi switch owns the conversation',async()=>{
    const r=rig({pendingWiSwitch:{ref:'e'.repeat(64),target:'wi_b',resumed:false,at:'t',
      origin:{sessionId:'source'},dest:{sessionId:'target'}} as never});
    const start=vi.fn();
    expect(await adoptAgentRolloverRequests({dir:r.dir,stateManager:r.stateManager,runtime:r.runtime as any,start})).toEqual([]);
    expect(start).not.toHaveBeenCalled();
    expect(existsSync(r.path)).toBe(true);
  });
});


it.each(['rollover','switch'] as const)('keeps a scoped canonical recovery blocked behind a committed busy-source %s notice until its result and handover',async(kind)=>{
  const {EventEmitter}=await import('node:events');
  const {createMaintenanceBarrier}=await import('../src/maintenance-barrier.js');
  const {createConversationRuntimeManager}=await import('../src/conversation-runtime.js');
  const {createKeyedRecoveryDispatch}=await import('../src/keyed-recovery-dispatch.js');
  const {rolloverNativeSession}=await import('../src/native-session-rollover.js');
  const {adoptAgentSwitchRequests,readAgentSwitchRequests}=await import('../src/agent-switch-request.js');
  const r=rig(),key='human:pulse',events=new EventEmitter(),order:string[]=[],procs=new Map<string,any>();
  if(kind==='switch')writeFileSync(r.path,JSON.stringify({schema:'harness.agent-switch-request/v1',ref:REF,wi:'wi_fixture',target:'wi_target',tenant:key,source_native_id:'source'}));
  r.stateManager.updateSession=(_key,patch)=>Object.assign(r.session,patch);r.stateManager.flushStrict=()=>{};
  let observed=false,accepted=false;
  const barrier=createMaintenanceBarrier(),begin=barrier.startupResumeByKey(),runtime=createConversationRuntimeManager({barrier});
  const adapter={id:'cc',
    // Busy is a manual status flag; this immediate-send fake owns no FIFO or preparing payload.
    prepareCustody:()=>[],custodyKeys:()=>[],releaseCustody:()=>{},
    spawn:async(config:any)=>{const proc={tenantId:key,runtime:'cc',sessionId:config.sessionId,state:'ready',process:{pid:102}};procs.set(key,proc);return proc;},get:(key:string)=>procs.get(key),getAll:()=>[...procs.values()],getStatus:()=>[],send:async(_key:string,message:any)=>{if(String(message.content).includes('Host continuation operation')){observed=true;order.push('handover');}else order.push('new N');},kill:async(key:string)=>{procs.delete(key);},killAll:async()=>{procs.clear();},on:events.on.bind(events),dispose:()=>{},emitShutdown:()=>new Set()};runtime.register(adapter as never);
  await adapter.spawn({sessionId:'source'});procs.get(key).state='busy';
  const control=async(request:any)=>{if(request.stage==='accept')accepted=true;return {status:'read_only',session_handover:{ref:REF,wi:'wi_fixture',source_native_id:'source',target_session_id:'target',runtime:'cc',prepared:true,accepted,target_session_exists:observed,target_bootstrap_observed:observed}};};
  const dispatch=createKeyedRecoveryDispatch(key=>barrier.runRecovery(key),()=>{});events.on('response',(_key,message)=>{if(message.type==='result')dispatch.start([key]);});
  let initial!:Promise<void>;
  try{
    begin(register=>{initial=register(key,async ticket=>{
      if(kind==='rollover')await adoptAgentRolloverRequests({tenant:key,dir:r.dir,stateManager:r.stateManager,runtime,start:request=>rolloverNativeSession({poolKey:key,agent:{id:'pulse',name:'Pulse',emoji:'P',workspace:'/tmp',runtime:'cc'} as never,runtime,stateManager:r.stateManager,channel:'telegram',ref:request.ref,origin:'agent',sourceNativeId:'source',recovery:ticket,control:control as never})});
      else await adoptAgentSwitchRequests({tenant:key,dir:r.dir,stateManager:r.stateManager,runtime,start:async()=>{order.push('handover');r.session.sessionId='target';procs.get(key).sessionId='target';return {};}});
      // index's native phase completion condition includes committed notices deferred by a busy source.
      if(r.session.pendingNativeRollover||r.session.pendingWiSwitch||readAgentRolloverRequests(r.dir).some(request=>request.tenant===key)||readAgentSwitchRequests(r.dir).some(request=>request.tenant===key))throw new Error('native_recovery_pending');
      order.push('channel');
    });});
    await expect(initial).rejects.toThrow('native_recovery_pending');expect(r.session.pendingNativeRollover).toBeUndefined();expect(existsSync(r.path)).toBe(true);
    const newer=runtime.send(key,{type:'human',content:'new N'},{onAccepted:()=>{}});void newer.catch(()=>{});
    await new Promise(resolve=>setImmediate(resolve));expect(order).toEqual([]);
    procs.get(key).state='ready';events.emit('response',key,{type:'result'});
    await vi.waitFor(()=>expect(order).toEqual(['handover','channel','new N']));await newer;
    expect(existsSync(r.path)).toBe(false);expect(r.session.pendingNativeRollover).toBeUndefined();
  }finally{runtime.dispose();}
});
