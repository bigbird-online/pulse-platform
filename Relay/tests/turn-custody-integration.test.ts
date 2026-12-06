import {describe,it,expect,vi,afterEach} from 'vitest';
import {EventEmitter} from 'node:events';
import {PassThrough} from 'node:stream';
import {mkdtempSync,rmSync,readFileSync,writeFileSync,realpathSync} from 'node:fs';
import {join} from 'node:path';
import {tmpdir} from 'node:os';
import {createPool} from '../src/pool.js';
import {createConversationRuntimeManager,createPoolConversationAdapter,type ConversationRuntimeAdapter} from '../src/conversation-runtime.js';
import {createMaintenanceBarrier} from '../src/maintenance-barrier.js';
import {createStateManager} from '../src/state.js';
import {persistQueuedTurns,replayPendingTurns} from '../src/shutdown-interrupts.js';
import {handleReset} from '../src/commands.js';
import type {StreamJsonMessage} from '../src/types.js';

const fixture=vi.hoisted(()=>({failDirectory:false,data:'',standing:async()=>[] as unknown[],access:async()=>[] as unknown[],spawn:undefined as unknown as (...args:unknown[])=>unknown}));
vi.mock('node:fs',async original=>{const real=await original<typeof import('node:fs')>();return {...real,fsyncSync:(fd:number)=>{if(fixture.failDirectory&&real.fstatSync(fd).isDirectory())throw new Error('directory fsync failed after rename');real.fsyncSync(fd);}};});
vi.mock('node:child_process',async original=>({...await original<typeof import('node:child_process')>(),spawn:(...args:unknown[])=>fixture.spawn(...args)}));
vi.mock('../src/managed-paths.js',async original=>({...await original<typeof import('../src/managed-paths.js')>(),managedRelayPath:(key:string,selected?:string)=>key==='dataDir'?fixture.data:selected}));
vi.mock('../src/owned-process.js',async()=>({spawnOwnedProcess:(await import('node:child_process')).spawn}));
vi.mock('../src/native-work-item-command.js',async original=>({...await original<typeof import('../src/native-work-item-command.js')>(),nodeWorkItemCore:()=>({extension:'/fixture/ext.mjs',python:'/fixture/python',entrypoint:'/fixture/harness.pyz'}),readSessionAccess:async()=>({access:await fixture.access(),standing:[],workspaces:[]})}));
vi.mock('../src/native-core-runtime.js',async original=>({...await original<typeof import('../src/native-core-runtime.js')>(),observeNativeSession:()=>{}}));
vi.mock('../src/standing-access.js',async original=>({...await original<typeof import('../src/standing-access.js')>(),standingAccessFor:()=>fixture.standing()}));

function deferred<T=void>(){let resolve!:(value:T)=>void;const promise=new Promise<T>(done=>{resolve=done;});return {promise,resolve};}
function child(pid:number){const proc=Object.assign(new EventEmitter(),{stdin:new PassThrough(),stdout:new PassThrough(),stderr:new PassThrough(),pid,killed:false,kill:vi.fn()});proc.kill.mockImplementation(()=>{proc.killed=true;proc.emit('exit',0,'SIGTERM');return true;});return proc;}
const directories:string[]=[];
afterEach(()=>{fixture.failDirectory=false;fixture.standing=async()=>[];fixture.access=async()=>[];for(const path of directories.splice(0))rmSync(path,{recursive:true,force:true});});
function rig(registerCurrent=true){
  const dir=mkdtempSync(join(tmpdir(),'turn-custody-real-'));directories.push(dir);fixture.data=realpathSync(dir);const key='fixture:agent',statePath=join(dir,'state.json'),state=createStateManager(statePath);
  state.updateSession(key,{poolKey:key,agentId:'agent',runtime:'cc',sessionId:'original',status:'active',lastActivity:Date.now(),turnCount:0,maxTurns:100});state.flushStrict();
  let manager!:ReturnType<typeof createConversationRuntimeManager>;
  const barrier=createMaintenanceBarrier(Date.now,{custody:{prepare:()=>manager.prepareMaintenance(),unsecured:()=>manager.maintenanceUnsecured(),release:()=>manager.releaseMaintenance()},
    recordTurn:turn=>{persistQueuedTurns(state,[turn],Date.now());state.flushStrict();return true;}});
  manager=createConversationRuntimeManager({barrier,stateManager:state,nativeRecoveryPending:()=>false});manager.on('error',()=>{});
  const pool=createPool({ccMode:'print',cleanupIntervalMs:999999,primaryToken:'fixture-primary',fallbackToken:'fixture-fallback',onShutdownQueued:(tenant,turns)=>{persistQueuedTurns(state,turns.map(turn=>({...turn,tenantId:tenant,runtime:'cc'})),Date.now());state.flushStrict();}});manager.register(createPoolConversationAdapter(pool));
  const agent={id:'agent',name:'Agent',emoji:'A',runtime:'cc',workspace:dir,harnessAgentId:'actor',sessionId:'original'},router={getAgents:()=>[agent],getActiveAgent:()=>agent,poolKey:()=>key,resetSession:()=>{agent.sessionId='reset-session';return agent.sessionId;}};
  const start=barrier.startupResumeByKey();let oldTicket!:import('../src/types.js').RecoveryTicket;
  start(register=>{register(registerCurrent?key:'fixture:another-registered-key',async ticket=>{oldTicket=ticket;const session=state.getSession(key)!;if(!session.pendingMaintenanceTurns?.length)return;
    if(!manager.get(key))await manager.spawn({tenantId:key,runtime:'cc',workspace:dir,harnessAgentId:'actor',sessionId:session.sessionId,recoveryTicket:ticket});
    await replayPendingTurns(state,key,(message,submit)=>manager.send(key,message,submit),ticket);
  });});
  return {dir,key,state,statePath,barrier,manager,pool,router,agent,oldTicket:()=>oldTicket,async ready(){await manager.waitForRecovery(key);},dispose(){fixture.failDirectory=false;pool.dispose();manager.dispose();state.dispose();}};
}

describe('actual turn custody handoff',()=>{
  it('collects a no-process internal continuation and FIFO before reset, then ignores its late standing-access result',async()=>{
    const r=rig(),old=child(4001),fresh=child(4002),standing=deferred<unknown[]>();let calls=0;fixture.standing=()=>++calls===2?standing.promise:Promise.resolve([]);fixture.spawn=vi.fn().mockReturnValueOnce(old).mockReturnValueOnce(fresh);
    let input='';fresh.stdin.on('data',chunk=>{input+=chunk;});
    try{
      await r.ready();await r.manager.spawn({tenantId:r.key,runtime:'cc',workspace:r.dir,harnessAgentId:'actor',sessionId:'original'});await r.manager.send(r.key,{type:'human',content:'head'});
      const tail=r.manager.send(r.key,{type:'human',content:'old B'},{seq:50,onAccepted:()=>{}});void tail.catch(()=>{});await vi.waitFor(()=>expect(r.pool.custodyKeys?.()).toContain(r.key));
      old.stderr.write('401 authentication failed');await vi.waitFor(()=>expect(calls).toBe(2));expect(r.manager.get(r.key)).toBeUndefined();
      const reset=await handleReset('fixture','agent',{router:r.router as never,runtime:r.manager,stateManager:r.state});expect(reset.text).toContain('已强制重置');await tail;
      expect(r.state.getSession(r.key)?.forcedSessionResets?.at(-1)?.pendingTurns?.map(turn=>[turn.seq,turn.message.content])).toEqual([[50,'old B']]);
      await r.manager.spawn({tenantId:r.key,runtime:'cc',workspace:r.dir,harnessAgentId:'actor',sessionId:'reset-session'});await r.manager.send(r.key,{type:'human',content:'new C'});expect(input).toContain('new C');
      standing.resolve([]);await new Promise(resolve=>setImmediate(resolve));expect(r.manager.get(r.key)?.sessionId).toBe('reset-session');expect(fresh.kill).not.toHaveBeenCalled();expect(input).not.toContain('old B');expect(input).not.toContain('head');
    }finally{standing.resolve([]);r.dispose();}
  });

  it('freezes a preparation through rename-then-fsync failure and only the confirmed same-seq retry can execute it',async()=>{
    const r=rig(),old=child(4011),fresh=child(4012),access=deferred<unknown[]>();fixture.spawn=vi.fn().mockReturnValueOnce(old).mockReturnValueOnce(fresh);let input='';old.stdin.on('data',chunk=>{input+=chunk;});fresh.stdin.on('data',chunk=>{input+=chunk;});
    try{
      await r.ready();await r.manager.spawn({tenantId:r.key,runtime:'cc',workspace:r.dir,sessionId:'original'});fixture.access=()=>access.promise;
      const preparing=r.manager.send(r.key,{type:'human',content:'preserve exact B'},{seq:50,onAccepted:()=>{}});void preparing.catch(()=>{});await vi.waitFor(()=>expect(r.pool.custodyKeys?.()).toContain(r.key));
      const original=r.oldTicket(),signal=original.signal;fixture.failDirectory=true;
      expect(()=>r.manager.beginRecoveryControl(r.key)).toThrow('directory fsync failed');expect(signal.aborted).toBe(false);
      expect(JSON.parse(readFileSync(r.statePath,'utf8')).sessions[r.key].pendingMaintenanceTurns.map((turn:any)=>turn.seq)).toEqual([50]);
      r.state.flush();access.resolve([]);await new Promise(resolve=>setImmediate(resolve));expect(input).not.toContain('preserve exact B');expect(r.manager.maintenanceUnsecured()).toBeGreaterThan(0);
      fixture.failDirectory=false;const control=r.manager.beginRecoveryControl(r.key);await r.manager.kill(r.key);await control.finish('retry');await preparing;
      fixture.access=async()=>[];await r.manager.retryRecovery(r.key);expect(input.split('preserve exact B')).toHaveLength(2);expect(r.state.getSession(r.key)?.pendingMaintenanceTurns).toEqual([]);
      const reopened=createStateManager(r.statePath);reopened.load();expect(reopened.getSession(r.key)?.pendingMaintenanceTurns).toEqual([]);reopened.dispose();
    }finally{access.resolve([]);r.dispose();}
  });

  it('holds, retries and releases actual owners with no new sole-memory owner after the final confirmation',async()=>{
    const r=rig(),old=child(4021);fixture.spawn=()=>old;let input='';old.stdin.on('data',chunk=>{input+=chunk;});
    try{
      await r.ready();await r.manager.spawn({tenantId:r.key,runtime:'cc',workspace:r.dir,sessionId:'original'});await r.manager.send(r.key,{type:'human',content:'head'});
      const tail=r.manager.send(r.key,{type:'human',content:'old B'},{seq:50,onAccepted:()=>{}});void tail.catch(()=>{});await vi.waitFor(()=>expect(r.pool.custodyKeys?.()).toContain(r.key));
      fixture.failDirectory=true;const held=r.barrier.hold(60_000);if(!held.ok)throw new Error('hold failed');expect(held.status.custody?.confirmed).toBe(false);expect(held.status.unsecured).toBeGreaterThan(0);
      old.stdout.write(JSON.stringify({type:'result',subtype:'success',result:'head done'})+'\n');await new Promise(resolve=>setImmediate(resolve));expect(input).not.toContain('old B');
      fixture.failDirectory=false;expect(r.barrier.hold(60_000,held.token)).toMatchObject({ok:true,status:{custody:{confirmed:true}}});await tail;
      fixture.failDirectory=true;await expect(r.manager.send(r.key,{type:'human',content:'late unowned'})).rejects.toThrow('turn_custody_not_accepted');expect(r.barrier.status().unsecured??0).toBe(0);
      expect(r.state.getSession(r.key)?.pendingMaintenanceTurns?.map(turn=>turn.message.content)).toEqual(['old B']);fixture.failDirectory=false;
      let accepted=false;const newer=r.manager.send(r.key,{type:'human',content:'new N'},{onAccepted:()=>{accepted=true;}});void newer.catch(()=>{});expect(accepted).toBe(false);
      r.barrier.release(held.token);await vi.waitFor(()=>expect(accepted).toBe(true));expect(input.indexOf('old B')).toBeGreaterThan(-1);expect(input).not.toContain('new N');
      old.stdout.write(JSON.stringify({type:'result',subtype:'success',result:'B done'})+'\n');await newer;await vi.waitFor(()=>expect(input).toContain('new N'));
    }finally{r.dispose();}
  });
});

it('keeps an actual Codex fallback snapshot visible with zero processes, confirms it under hold, and never replays it from the stale spawn',async()=>{
  const {createCodexConversationRuntime}=await import('../src/codex-conversation-runtime.js');
  const r=rig(),source=child(4031),targetGate=deferred<void>(),targets=new Map<string,any>(),sent:string[]=[];fixture.spawn=()=>source;
  r.manager.register(createCodexConversationRuntime({codexBin:'fixture-codex',stateManager:r.state}));
  r.manager.register({id:'cc-sdk',prepareCustody:()=>[],custodyKeys:()=>[],releaseCustody:()=>{},spawn:async(config:any)=>{await targetGate.promise;const process={tenantId:r.key,runtime:'cc-sdk',state:'ready',sessionId:config.sessionId};targets.set(r.key,process);return process;},get:key=>targets.get(key),getAll:()=>[...targets.values()],getStatus:()=>[],send:async(_key,message)=>{sent.push(String(message.content));},kill:async(key)=>{targets.delete(key);},killAll:async()=>{targets.clear();},on:()=>{},emitShutdown:()=>new Set(),dispose:()=>{}} as ConversationRuntimeAdapter);
  try{
    await r.ready();r.state.updateSession(r.key,{runtime:'codex'});await r.manager.spawn({tenantId:r.key,runtime:'codex',conversationRuntimePreference:['codex','cc-sdk'],workspace:r.dir,sessionId:'original'});
    await r.manager.send(r.key,{type:'human',content:'fallback head'},{seq:50});await r.manager.send(r.key,{type:'human',content:'fallback tail'},{seq:51});source.emit('error',new Error('no output transport fault'));
    await vi.waitFor(()=>expect(r.manager.getAll()).toEqual([]));expect(r.manager.getStatus()).toContainEqual(expect.objectContaining({tenantId:r.key,state:'busy'}));expect(r.manager.maintenanceUnsecured()).toBeGreaterThan(0);
    fixture.failDirectory=true;const held=r.barrier.hold(60_000);if(!held.ok)throw new Error('hold refused');expect(held.status.custody?.confirmed).toBe(false);expect(held.status.unsecured).toBeGreaterThan(0);
    targetGate.resolve();await new Promise(resolve=>setImmediate(resolve));expect(sent).toEqual([]);expect(r.manager.maintenanceUnsecured()).toBeGreaterThan(0);
    fixture.failDirectory=false;expect(r.barrier.hold(60_000,held.token)).toMatchObject({ok:true,status:{custody:{confirmed:true}}});
    expect(r.state.getSession(r.key)?.pendingMaintenanceTurns?.map(turn=>[turn.seq,turn.message.content])).toEqual([[50,'fallback head'],[51,'fallback tail']]);expect(sent).toEqual([]);
    const reopened=createStateManager(r.statePath);reopened.load();expect(reopened.getSession(r.key)?.pendingMaintenanceTurns?.map(turn=>turn.seq)).toEqual([50,51]);reopened.dispose();
    r.manager.prepareShutdown();expect(r.manager.maintenanceUnsecured()).toBe(0);
  }finally{targetGate.resolve();r.dispose();}
});

it('mandatory shutdown freezes actual owners and remains retryable when strict confirmation fails after rename',async()=>{
  const r=rig(),old=child(4041);fixture.spawn=()=>old;let input='';old.stdin.on('data',chunk=>{input+=chunk;});
  try{
    await r.ready();await r.manager.spawn({tenantId:r.key,runtime:'cc',workspace:r.dir,sessionId:'original'});await r.manager.send(r.key,{type:'human',content:'head'});
    const tail=r.manager.send(r.key,{type:'human',content:'shutdown B'},{seq:50,onAccepted:()=>{}});void tail.catch(()=>{});await vi.waitFor(()=>expect(r.pool.custodyKeys?.()).toContain(r.key));
    fixture.failDirectory=true;expect(()=>r.manager.prepareShutdown()).toThrow('directory fsync failed');expect(r.manager.maintenanceUnsecured()).toBeGreaterThan(0);
    old.stdout.write(JSON.stringify({type:'result',subtype:'success',result:'head done'})+'\n');await new Promise(resolve=>setImmediate(resolve));expect(input).not.toContain('shutdown B');
    fixture.failDirectory=false;r.manager.prepareShutdown();await tail;expect(r.manager.maintenanceUnsecured()).toBe(0);
    const reopened=createStateManager(r.statePath);reopened.load();expect(reopened.getSession(r.key)?.pendingMaintenanceTurns?.map(turn=>[turn.seq,turn.message.content])).toEqual([[50,'shutdown B']]);expect(reopened.getSession(r.key)?.wasBusyAtShutdown).not.toBe(true);reopened.dispose();
  }finally{r.dispose();}
});


it('restores an unregistered live key after a hold before newer input, without blocking another key',async()=>{
  const r=rig(false),old=child(4051),healthy=child(4052);fixture.spawn=vi.fn().mockReturnValueOnce(old).mockReturnValueOnce(healthy);
  let input='',healthyInput='';old.stdin.on('data',chunk=>{input+=chunk;});healthy.stdin.on('data',chunk=>{healthyInput+=chunk;});
  const other='fixture:healthy';
  try{
    await r.ready();await r.manager.spawn({tenantId:r.key,runtime:'cc',workspace:r.dir,sessionId:'original'});
    r.state.updateSession(other,{poolKey:other,agentId:'healthy',runtime:'cc',sessionId:'healthy-session',status:'active',lastActivity:Date.now(),turnCount:0,maxTurns:100});r.state.flushStrict();
    await r.manager.spawn({tenantId:other,runtime:'cc',workspace:r.dir,sessionId:'healthy-session'});
    await r.manager.send(r.key,{type:'human',content:'head'});
    const tail=r.manager.send(r.key,{type:'human',content:'unregistered old B'},{seq:50,onAccepted:()=>{}});void tail.catch(()=>{});
    await vi.waitFor(()=>expect(r.pool.custodyKeys?.()).toContain(r.key));
    const held=r.barrier.hold(60_000);if(!held.ok)throw new Error('hold failed');expect(held.status.custody?.confirmed).toBe(true);await tail;
    old.stdout.write(JSON.stringify({type:'result',subtype:'success',result:'head done'})+'\n');await new Promise(resolve=>setImmediate(resolve));
    let accepted=false;const newer=r.manager.send(r.key,{type:'human',content:'unregistered new N'},{seq:51,onAccepted:()=>{accepted=true;}});void newer.catch(()=>{});
    expect(r.state.getSession(r.key)?.pendingMaintenanceTurns?.map(turn=>turn.seq)).toEqual([50]);expect(accepted).toBe(false);
    r.barrier.release(held.token);
    await r.manager.send(other,{type:'human',content:'healthy independent'});expect(healthyInput).toContain('healthy independent');
    await vi.waitFor(()=>expect(input).toContain('unregistered old B'),{timeout:750});
    await vi.waitFor(()=>expect(accepted).toBe(true));expect(input).not.toContain('unregistered new N');
    expect(r.state.getSession(r.key)?.pendingMaintenanceTurns).toEqual([]);
    old.stdout.write(JSON.stringify({type:'result',subtype:'success',result:'old B done'})+'\n');await newer;
    expect(input.indexOf('unregistered old B')).toBeLessThan(input.indexOf('unregistered new N'));
    expect(input.split('unregistered old B')).toHaveLength(2);expect(input.split('unregistered new N')).toHaveLength(2);
  }finally{r.dispose();}
});


it('keeps the existing canonical failure instead of using the missing custody plan',async()=>{
  const r=rig(false),old=child(4061);fixture.spawn=()=>old;let input='';old.stdin.on('data',chunk=>{input+=chunk;});
  const owner={isCurrent:()=>true},canonical=vi.fn(async()=>{throw new Error('recovery_operation_unavailable');});
  try{
    await r.ready();await r.manager.spawn({tenantId:r.key,runtime:'cc',workspace:r.dir,sessionId:'original'});
    await r.manager.send(r.key,{type:'human',content:'head'});
    const tail=r.manager.send(r.key,{type:'human',content:'canonical old B'},{seq:50,onAccepted:()=>{}});void tail.catch(()=>{});
    await vi.waitFor(()=>expect(r.pool.custodyKeys?.()).toContain(r.key));
    r.barrier.registerRecovery(r.key,canonical,owner);
    const held=r.barrier.hold(60_000);if(!held.ok)throw new Error('hold failed');await tail;
    old.stdout.write(JSON.stringify({type:'result',subtype:'success',result:'head done'})+'\n');
    r.barrier.release(held.token);await vi.waitFor(()=>expect(canonical).toHaveBeenCalledOnce());
    await expect(r.manager.retryRecovery(r.key)).rejects.toThrow('recovery_operation_unavailable');
    expect(canonical).toHaveBeenCalledTimes(2);expect(input).not.toContain('canonical old B');
    expect(r.state.getSession(r.key)?.pendingMaintenanceTurns?.map(turn=>turn.seq)).toEqual([50]);
    r.barrier.registerRecovery(r.key,ticket=>replayPendingTurns(r.state,r.key,(message,submit)=>r.manager.send(r.key,message,submit),ticket).then(()=>{}),owner);
    await r.manager.retryRecovery(r.key);expect(input.split('canonical old B')).toHaveLength(2);
  }finally{r.dispose();}
});


it('restores an unregistered SDK key after native init changed its cached spawn identity',async()=>{
  const {createCcSdkConversationRuntime}=await import('../src/cc-sdk-conversation-runtime.js');
  const r=rig(false),head=deferred<void>(),tailGate=deferred<void>(),sent:string[]=[];
  const runtime=createCcSdkConversationRuntime({stateManager:r.state,idleResidenceMs:999999,sdk:{query:({prompt})=>({async *[Symbol.asyncIterator](){
    let init=false;for await(const user of prompt){
      const text=String(user.message.content);sent.push(text);
      if(!init){init=true;yield {type:'system',subtype:'init',session_id:'sdk-native-session'};}
      if(text==='SDK head')await head.promise;
      if(text==='SDK old B')await tailGate.promise;
      yield {type:'result',subtype:'success',session_id:'sdk-native-session',is_error:false};
    }
  }})}});
  r.manager.register(runtime);r.state.updateSession(r.key,{runtime:'cc-sdk'});
  try{
    await r.ready();await r.manager.spawn({tenantId:r.key,runtime:'cc-sdk',workspace:r.dir,sessionId:'original'});
    await r.manager.send(r.key,{type:'human',content:'SDK head'});
    await vi.waitFor(()=>expect(r.state.getSession(r.key)?.sessionId).toBe('sdk-native-session'));
    const tail=r.manager.send(r.key,{type:'human',content:'SDK old B'},{seq:50,onAccepted:()=>{}});void tail.catch(()=>{});
    await vi.waitFor(()=>expect(runtime.custodyKeys?.()).toContain(r.key));
    const held=r.barrier.hold(60_000);if(!held.ok)throw new Error('hold failed');expect(held.status.custody?.confirmed).toBe(true);await tail;
    head.resolve();await vi.waitFor(()=>expect(runtime.get(r.key)?.state).toBe('ready'));
    let accepted=false;const newer=r.manager.send(r.key,{type:'human',content:'SDK new N'},{seq:51,onAccepted:()=>{accepted=true;}});void newer.catch(()=>{});
    r.barrier.release(held.token);await vi.waitFor(()=>expect(sent).toEqual(['SDK head','SDK old B']));
    await vi.waitFor(()=>expect(accepted).toBe(true));expect(r.state.getSession(r.key)?.pendingMaintenanceTurns).toEqual([]);
    tailGate.resolve();await newer;await vi.waitFor(()=>expect(sent).toEqual(['SDK head','SDK old B','SDK new N']));
  }finally{head.resolve();tailGate.resolve();r.dispose();}
});

it('resumes the original print publication after its head result and normal child exit during a hold',async()=>{
  const r=rig(false),old=child(4071),fresh=child(4072);fixture.spawn=vi.fn().mockReturnValueOnce(old).mockReturnValueOnce(fresh);
  let input='';fresh.stdin.on('data',chunk=>{input+=chunk;});
  try{
    await r.ready();await r.manager.spawn({tenantId:r.key,runtime:'cc',workspace:r.dir,sessionId:'original'});
    await r.manager.send(r.key,{type:'human',content:'head before normal exit'});
    const tail=r.manager.send(r.key,{type:'human',content:'normal-exit old B'},{seq:50,onAccepted:()=>{}});void tail.catch(()=>{});
    await vi.waitFor(()=>expect(r.pool.custodyKeys?.()).toContain(r.key));
    const held=r.barrier.hold(60_000);if(!held.ok)throw new Error('hold failed');await tail;
    old.stdout.write(JSON.stringify({type:'result',subtype:'success',result:'head done'})+'\n');old.emit('exit',0,null);
    expect(r.manager.get(r.key)?.state??'dead').toBe('dead');
    let accepted=false;const newer=r.manager.send(r.key,{type:'human',content:'normal-exit new N'},{seq:51,onAccepted:()=>{accepted=true;}});void newer.catch(()=>{});
    r.barrier.release(held.token);await vi.waitFor(()=>expect(input).toContain('normal-exit old B'));
    await vi.waitFor(()=>expect(accepted).toBe(true));expect(input).not.toContain('normal-exit new N');
    expect(r.state.getSession(r.key)?.pendingMaintenanceTurns).toEqual([]);expect(r.state.getSession(r.key)?.wasBusyAtShutdown).not.toBe(true);
    fresh.stdout.write(JSON.stringify({type:'result',subtype:'success',result:'old B done'})+'\n');await newer;
    expect(input.indexOf('normal-exit old B')).toBeLessThan(input.indexOf('normal-exit new N'));
    expect(input.split('normal-exit old B')).toHaveLength(2);expect(fixture.spawn).toHaveBeenCalledTimes(2);
  }finally{r.dispose();}
});

it('does not hand old pending to a late same-session manager publication after barrier admission',async()=>{
  const r=rig(false),old=child(4081),foreign=child(4082),standing=deferred<unknown[]>(),admitted=deferred<void>(),dispatch=deferred<void>();
  fixture.spawn=vi.fn().mockReturnValueOnce(old).mockReturnValueOnce(foreign);let calls=0,input='';foreign.stdin.on('data',chunk=>{input+=chunk;});
  fixture.standing=()=>++calls===2?standing.promise:Promise.resolve([]);
  try{
    await r.ready();await r.manager.spawn({tenantId:r.key,runtime:'cc',workspace:r.dir,harnessAgentId:'actor',sessionId:'original'});
    await r.manager.send(r.key,{type:'human',content:'head'});
    const tail=r.manager.send(r.key,{type:'human',content:'keep old publication B'},{seq:50,onAccepted:()=>{}});void tail.catch(()=>{});
    await vi.waitFor(()=>expect(r.pool.custodyKeys?.()).toContain(r.key));
    // This ordinary attempt passed the key gate before the hold; its late publication is a different owner.
    const replacement=r.manager.spawn({tenantId:r.key,runtime:'cc',workspace:r.dir,harnessAgentId:'actor',sessionId:'original',resume:true});void replacement.catch(()=>{});
    await vi.waitFor(()=>expect(calls).toBe(2));
    const held=r.barrier.hold(60_000);if(!held.ok)throw new Error('hold failed');await tail;
    old.stdout.write(JSON.stringify({type:'result',subtype:'success',result:'head done'})+'\n');
    const admit=r.barrier.admit.bind(r.barrier);
    vi.spyOn(r.barrier,'admit').mockImplementation(async(...args)=>{const result=await admit(...args);if(args[2].content==='keep old publication B'&&args[3]?.recovery){admitted.resolve();await dispatch.promise;}return result;});
    r.barrier.release(held.token);await admitted.promise;
    standing.resolve([]);await replacement;expect(r.manager.get(r.key)?.process).toBe(foreign);
    dispatch.resolve();await vi.waitFor(()=>expect(r.barrier.status().recovery?.conversations).toContainEqual({tenantId:r.key,state:'blocked'}));
    expect(input).not.toContain('keep old publication B');expect(r.state.getSession(r.key)?.pendingMaintenanceTurns?.map(turn=>turn.seq)).toEqual([50]);
  }finally{standing.resolve([]);dispatch.resolve();r.dispose();}
});

it('resumes a confirmed preparing turn without inventing an unfinished executing head',async()=>{
  const r=rig(false),old=child(4091),fresh=child(4092),access=deferred<unknown[]>();
  fixture.spawn=vi.fn().mockReturnValueOnce(old).mockReturnValueOnce(fresh);let input='';fresh.stdin.on('data',chunk=>{input+=chunk;});
  try{
    await r.ready();await r.manager.spawn({tenantId:r.key,runtime:'cc',workspace:r.dir,sessionId:'original'});
    fixture.access=()=>access.promise;
    const preparing=r.manager.send(r.key,{type:'human',content:'preparing old B'},{seq:50,onAccepted:()=>{}});void preparing.catch(()=>{});
    await vi.waitFor(()=>expect(r.pool.custodyKeys?.()).toContain(r.key));expect(r.pool.get(r.key)?.state).toBe('ready');
    const held=r.barrier.hold(60_000);if(!held.ok)throw new Error('hold failed');expect(held.status.custody?.confirmed).toBe(true);
    old.emit('exit',0,null);access.resolve([]);await preparing;fixture.access=async()=>[];
    r.barrier.release(held.token);await vi.waitFor(()=>expect(input).toContain('preparing old B'));
    expect(input.split('preparing old B')).toHaveLength(2);expect(r.state.getSession(r.key)?.pendingMaintenanceTurns).toEqual([]);
  }finally{access.resolve([]);r.dispose();}
});
