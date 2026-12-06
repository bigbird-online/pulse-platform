import {describe,it,expect,vi} from 'vitest';
import {rolloverNativeSession,cancelNativeRollover} from '../src/native-session-rollover.js';
import {conversationLaunch} from '../src/conversation-launch.js';
import {switchContinuation,workItemFacts} from '../src/native-work-item-command.js';
import {execFileSync} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import {canonicalPython} from './helpers/canonical-python.js';
import type {AgentConfig,StateManager,PersistedSession} from '../src/types.js';
import type {CommandRuntime} from '../src/commands.js';

function fixture(){
  const poolKey='human:pulse',ref='a'.repeat(64);
  const state:PersistedSession={poolKey,agentId:'pulse',runtime:'pi',sessionId:'source',
    status:'active',lastActivity:1,turnCount:1,maxTurns:100};
  let live:any={sessionId:'source',state:'ready',runtime:'pi',process:{pid:101}};
  const dispatched=new Set<string>();
  const runtime={get:vi.fn(()=>live),kill:vi.fn(async()=>{live=undefined;}),
    spawn:vi.fn(async(config:any)=>{live={sessionId:config.sessionId,state:'ready',runtime:config.runtime,process:{pid:102}};return live;}),
    sendIdempotent:vi.fn(async(_key:string,_message:any,id:string)=>{dispatched.add(id);})};
  const stateManager={getSession:()=>state,updateSession:(_key:string,patch:any)=>Object.assign(state,patch),
    flushStrict:vi.fn()} as unknown as StateManager;
  let prepared=false,accepted=false;
  const control=vi.fn(async(request:any)=>{
    if(request.stage==='prepare')prepared=true;
    if(request.stage==='accept') {expect(prepared).toBe(true);expect(live.sessionId).toBe('target');accepted=true;}
    return {status:'read_only',session_handover:{ref,wi:'wi_20261130_001',source_native_id:'source',
      target_session_id:'target',runtime:'pi',prepared,accepted,target_session_exists:live?.sessionId==='target',target_bootstrap_observed:dispatched.size>0}};
  });
  const input={poolKey,ref,agent:{id:'pulse',name:'Pulse',emoji:'P',workspace:'/workspace',runtime:'pi'} as AgentConfig,
    runtime:runtime as unknown as CommandRuntime,stateManager,channel:'telegram' as const,control};
  return {input,runtime,control,state,dispatched,get live(){return live;}};
}

describe('core-owned native session rollover transport',()=>{
  it('prepares before stop, verifies actual successor, and redelivery reuses the original handover',async()=>{
    const f=fixture();
    expect((await rolloverNativeSession(f.input)).session_handover?.accepted).toBe(true);
    expect(f.state.sessionId).toBe('target');
    expect(f.state.pendingNativeRollover).toBeUndefined();
    expect(f.state.nativeSessionHistory?.[0].sessionId).toBe('source');
    const calls=f.control.mock.calls.map(([r])=>r.stage);
    expect(calls).toEqual(['inspect','prepare','accept','inspect']);
    expect(f.runtime.spawn.mock.calls[0][0].nativeHandoverRef).toBe(f.input.ref);
    await rolloverNativeSession(f.input);
    expect(f.runtime.kill).toHaveBeenCalledTimes(1);
    expect(f.runtime.spawn).toHaveBeenCalledTimes(1);
    expect(f.dispatched.size).toBe(1);
  });

  it('starts the successor with a Chinese start card: the WI, why, the latest checkpoint, the execution right and the WI to declare',async()=>{
    const f=fixture();
    const base=f.control.getMockImplementation()!;
    // The relay-session wire answer: handover facts plus the bounded start_card (harness cli.py handover_answer).
    f.control.mockImplementation(async(request:any)=>({...await base(request),
      start_card:{title:'开工注入瘦身',latest_checkpoint:'下一步：开 PR'}}));
    await rolloverNativeSession(f.input);
    const content=f.runtime.sendIdempotent.mock.calls[0][1].content as string;
    expect(content).toBe('[Host session continuation：换会话接续，不是新的人类决定。]\n'
      +'[Host continuation operation: '+f.input.ref+']\n'
      +'接续 wi_20261130_001：「开工注入瘦身」。\n原因：人类发了 /wi rollover，把这个 WI 换到新会话。\n'
      +'最新检查点：下一步：开 PR\n执行权：在本会话。\n不新建 WI。\n先声明本请求属于 WI wi_20261130_001。');
    expect(content.split(f.input.ref)).toHaveLength(2);
    // Marked as naming its WI: the runtime adds no declaration reminder.
    expect(f.runtime.sendIdempotent.mock.calls[0][1].relay_named_request_wi).toBe('wi_20261130_001');
  });

  it('a retried bootstrap keeps the checkpoint but no longer claims the right: the WI may have stopped meanwhile',async()=>{
    const f=fixture();
    const base=f.control.getMockImplementation()!;
    f.control.mockImplementation(async(request:any)=>({...await base(request),
      start_card:{title:'开工注入瘦身',latest_checkpoint:'下一步：开 PR'}}));
    f.runtime.sendIdempotent.mockRejectedValueOnce(new Error('dispatch unavailable'));
    await expect(rolloverNativeSession(f.input)).rejects.toThrow('dispatch unavailable');
    // The human stops the WI before the retry; the readback still says accepted (history).
    await rolloverNativeSession({...f.input,ref:undefined});
    expect(f.control.mock.calls.filter(([r])=>r.stage==='accept')).toHaveLength(1);
    const [first,second]=f.runtime.sendIdempotent.mock.calls.map(call=>call[1].content as string);
    expect(first).toContain('执行权：在本会话。');
    expect(second).toContain('接续 wi_20261130_001：「开工注入瘦身」。');
    expect(second).toContain('最新检查点：下一步：开 PR');
    expect(second).toContain('执行权：未确认，按 pulse_work_item 开工判读核对。');
  });

  it('names the Agent\'s own request_rollover and, without readback facts, how to read them',async()=>{
    const f=fixture();
    const base=f.control.getMockImplementation()!;
    // Relay's accept did not read back committed when the card is written.
    f.control.mockImplementation(async(request:any)=>{const r:any=await base(request);
      return {...r,session_handover:{...r.session_handover,accepted:false}};});
    await rolloverNativeSession({...f.input,origin:'agent'});
    const content=f.runtime.sendIdempotent.mock.calls[0][1].content as string;
    expect(content).toContain('原因：你在前一会话用 request_rollover 请求换会话。');
    expect(content).toContain('最新检查点：用 pulse_work_item resume 该 WI，读 result.latest_checkpoint。');
    expect(content).toContain('执行权：未确认，');
    expect(content).not.toMatch(/Preserve|outstanding human decision/);
  });

  it('a denied accept (a cc successor before its first log row) keeps the prepared checkpoint and leaves the right unconfirmed',async()=>{
    // 12-04 Pulse rollover: Relay's accept answered authority_denied with no session_handover and no
    // start_card; the card lost the checkpoint. The right stays unconfirmed: Relay cannot read it.
    const f=fixture();
    const base=f.control.getMockImplementation()!;
    f.control.mockImplementation(async(request:any)=>request.stage==='accept'
      ?{status:'rejected',error:{code:'authority_denied'}}
      :{...await base(request),start_card:{title:'开工注入瘦身',latest_checkpoint:'下一步：开 PR'}});
    await rolloverNativeSession({...f.input,origin:'agent'});
    expect(f.control.mock.calls.map(([r])=>r.stage)).toEqual(['inspect','prepare','accept','inspect']);
    const content=f.runtime.sendIdempotent.mock.calls[0][1].content as string;
    expect(content).toContain('接续 wi_20261130_001：「开工注入瘦身」。');
    expect(content).toContain('最新检查点：下一步：开 PR\n');
    expect(content).toContain('执行权：未确认，按 pulse_work_item 开工判读核对。');
  });

  it('a successor with no process yet (cc-sdk starts its engine on the bootstrap send) keeps the checkpoint, the right unconfirmed',async()=>{
    const f=fixture();
    f.runtime.spawn.mockImplementation(async(config:any)=>({sessionId:config.sessionId,state:'ready',runtime:config.runtime}) as any);
    const checkpoint='下一步：'+'细'.repeat(700);
    const base=f.control.getMockImplementation()!;
    f.control.mockImplementation(async(request:any)=>({...await base(request),start_card:{latest_checkpoint:checkpoint}}));
    await rolloverNativeSession(f.input);
    expect(f.control.mock.calls.map(([r])=>r.stage)).not.toContain('accept');
    const content=f.runtime.sendIdempotent.mock.calls[0][1].content as string;
    expect(content).toContain('最新检查点：'+checkpoint+'\n');
    expect(content).toContain('执行权：未确认，按 pulse_work_item 开工判读核对。');
  });

  it('marks a checkpoint the real core clipped, on rollover and on switch, even when Relay folds it shorter',async()=>{
    // U+FEFF is kept and counted by the core (Python str.split) but folded by Relay's \s: the core
    // cuts at 1600 code points, Relay sees about 700 and would not clip on its own.
    const harness=fileURLToPath(new URL('../../agent-harness',import.meta.url));
    const script='import json,sys\nsys.path.insert(0,sys.argv[1])\nfrom harness_rewrite import cli\n'
      +'s="\\U0001F600"*700+"\\ufeff"*900+"仍有后续动作"\n'
      +'r={"status":"read_only","result":{"current_observation":{"title":"T","records":[{"kind":"CheckpointRecorded","record":{"summary":s}}]}},'
      +'"capabilities":[{"name":"local_work","state":"available","reason":"current_grant"}]}\n'
      +'print(json.dumps({"rollover":cli.handover_answer(r),"switch":cli.switch_answer(r,r)},ensure_ascii=False))';
    const answers=JSON.parse(execFileSync(canonicalPython,['-I','-B','-c',script,harness],{encoding:'utf8'}));
    const mark='最新检查点（已截断，全文用 pulse_work_item resume 该 WI，读 result.latest_checkpoint）：';
    expect(answers.rollover.start_card.latest_checkpoint_truncated).toBe(true);
    const f=fixture();
    const base=f.control.getMockImplementation()!;
    f.control.mockImplementation(async(request:any)=>({...await base(request),start_card:answers.rollover.start_card}));
    await rolloverNativeSession(f.input);
    const rolled=f.runtime.sendIdempotent.mock.calls[0][1].content as string;
    expect(rolled).toContain(mark);
    expect(rolled).not.toContain('仍有后续动作');
    const switched=switchContinuation({target:'wi_b',resumed:false,dest:{sessionId:'d',runtime:'cc'} as any,
      start:workItemFacts({start_card:answers.switch.start_card})},'human').text;
    expect(switched).toContain(mark);
    expect(switched).toContain('执行权：在本会话。');
  });

  it('an unknown source commit preserves the original process and the same request',async()=>{
    const f=fixture();
    const control=vi.fn(async()=>({status:'unknown'}));
    const input={...f.input,control};
    await rolloverNativeSession(input);await rolloverNativeSession(input);
    expect(f.runtime.kill).not.toHaveBeenCalled();expect(f.runtime.spawn).not.toHaveBeenCalled();
    expect(f.state.pendingNativeRollover?.ref).toBe(f.input.ref);
    expect(new Set(control.mock.calls.map((args:any)=>(args[0] as any).ref)).size).toBe(1);
  });

  it('a failed physical spawn keeps one allocation and recovers without repeating the source decision',async()=>{
    const f=fixture();
    f.runtime.spawn.mockRejectedValueOnce(new Error('fixture launch failed'));
    await expect(rolloverNativeSession(f.input)).rejects.toThrow('fixture launch failed');
    expect(f.state.pendingNativeRollover?.targetSessionId).toBe('target');
    expect((await rolloverNativeSession({...f.input,ref:undefined})).session_handover?.accepted).toBe(true);
    expect(f.control.mock.calls.filter(([r])=>r.stage==='prepare')).toHaveLength(1);
    expect(f.runtime.spawn.mock.calls.map(([config])=>config.sessionId)).toEqual(['target','target']);
    expect(f.runtime.spawn.mock.calls.map(([config])=>config.resume)).toEqual([false,false]);
  });

  it('a bootstrap dispatch failure remains resumable even after acceptance has committed',async()=>{
    const f=fixture();
    f.runtime.sendIdempotent.mockRejectedValueOnce(new Error('dispatch unavailable'));
    await expect(rolloverNativeSession(f.input)).rejects.toThrow('dispatch unavailable');
    expect(f.state.pendingNativeRollover?.ref).toBe(f.input.ref);
    await rolloverNativeSession({...f.input,ref:undefined});
    expect(f.runtime.kill).toHaveBeenCalledTimes(1);
    expect(f.runtime.spawn).toHaveBeenCalledTimes(1);
    expect(f.dispatched.size).toBe(1);
  });
});

describe('native session core answer',()=>{
  it('never logs stderr text, even a single token line, and logs only controlled fields',async()=>{
    const {readSessionControl}=await import('../src/native-session-rollover.js');
    const log=vi.spyOn(console,'error').mockImplementation(()=>{});
    expect(readSessionControl('inspect',null,'{"status":"read_only"}','ghp_fixturesecret\n')).toEqual({status:'read_only'});
    expect(readSessionControl('inspect',Object.assign(new Error('exit'),{code:2}),
      JSON.stringify({status:'rejected',error:{code:'source_unavailable',exception_type:'AttributeError'}}),'Traceback /Users/x\n'))
      .toMatchObject({status:'rejected'});
    expect(log.mock.calls.at(-1)?.[0]).toEqual({msg:'Native session core diagnostic',stage:'inspect',code:'source_unavailable',
      exception:'AttributeError',exitCode:2,signal:undefined,killed:false,stdoutBytes:expect.any(Number),stderrBytes:19});
    readSessionControl('accept',null,JSON.stringify({status:'rejected',error:{code:'ghp_Secret',exception_type:'ghp_fixturesecret'}}),'');
    expect(log.mock.calls.at(-1)?.[0]).toMatchObject({code:undefined,exception:undefined});
    expect(JSON.stringify(log.mock.calls)).not.toMatch(/ghp_|Secret|\/Users|Traceback/);
    const overflow=Object.assign(new Error('stdout maxBuffer length exceeded'),{code:'ERR_CHILD_PROCESS_STDIO_MAXBUFFER'});
    expect(readSessionControl('prepare',overflow,'{"status":"local_comm','')).toEqual({status:'unknown',error:{code:'native_session_result_unknown'}});
    expect(log.mock.calls.at(-1)?.[0]).toMatchObject({stage:'prepare',code:'native_session_result_unknown',exitCode:'ERR_CHILD_PROCESS_STDIO_MAXBUFFER'});
    log.mockRestore();
  });
});

describe('native session rollover after a human /reset',()=>{
  function afterReset(prepared:boolean,{standInSessionId='reset' as string|null,current='reset'}={}){
    const f=fixture();
    Object.assign(f.state,{sessionId:current,forcedSessionResets:[{sessionId:'source',resetAt:'2026-11-12T01:31:49Z'}],
      pendingNativeRollover:{ref:f.input.ref,sourceSessionId:'source',runtime:'pi',...(standInSessionId?{standInSessionId}:{})}});
    let live:any={sessionId:current,state:'ready',runtime:'pi',process:{pid:103}};
    f.runtime.get.mockImplementation(()=>live);
    f.runtime.kill.mockImplementation(async()=>{live=undefined;});
    f.runtime.spawn.mockImplementation(async(config:any)=>{live={sessionId:config.sessionId,state:'ready',runtime:config.runtime,process:{pid:102}};return live;});
    let accepted=false;
    const handover=()=>({ref:f.input.ref,wi:'wi_20261130_001',source_native_id:'source',target_session_id:'target',runtime:'pi',
      prepared,accepted,target_session_exists:live?.sessionId==='target',target_bootstrap_observed:f.dispatched.size>0});
    const control=vi.fn(async(request:any):Promise<any>=>{
      if(request.stage==='accept')accepted=true;
      return {status:'read_only',session_handover:handover()};
    });
    return {...f,control,handover,input:{...f.input,ref:undefined,control}};
  }

  it('carries a prepared original rollover past the session that the reset made',async()=>{
    const f=afterReset(true);
    expect((await rolloverNativeSession(f.input)).session_handover?.accepted).toBe(true);
    expect(f.runtime.kill).toHaveBeenCalledTimes(1);
    expect(f.state.sessionId).toBe('target');
    expect(f.state.pendingNativeRollover).toBeUndefined();
    expect(f.state.nativeSessionHistory?.at(-1)?.sessionId).toBe('reset');
    expect(f.control.mock.calls.map(([r])=>r.stage)).toEqual(['inspect','accept','inspect']);
  });

  it('retires an unprepared rollover only when the ledger reads back no source decision',async()=>{
    const f=afterReset(false);
    expect((await rolloverNativeSession(f.input)).retiredUnprepared).toBe(true);
    expect(f.state.pendingNativeRollover).toBeUndefined();
    expect(f.state.sessionId).toBe('reset');
    expect(f.runtime.kill).not.toHaveBeenCalled();expect(f.runtime.spawn).not.toHaveBeenCalled();
  });

  it.each([
    ['rejected',{status:'rejected',error:{code:'source_unavailable'}}],
    ['unknown',{status:'unknown',error:{code:'native_session_result_unknown'}}],
  ])('keeps the original plan when the ledger read is %s',async(_name,answer)=>{
    const f=afterReset(false);
    f.control.mockImplementation(async()=>answer);
    await rolloverNativeSession(f.input);
    expect(f.state.pendingNativeRollover?.ref).toBe('a'.repeat(64));
    expect(f.runtime.kill).not.toHaveBeenCalled();
  });

  it('never stops a session that the recorded reset did not make',async()=>{
    for(const options of [{standInSessionId:null},{standInSessionId:'reset',current:'unrelated'}]){
      const f=afterReset(true,options);
      await expect(rolloverNativeSession(f.input)).rejects.toThrow('native_rollover_conversation_changed');
      expect(f.runtime.kill).not.toHaveBeenCalled();
      expect(f.state.pendingNativeRollover?.ref).toBe('a'.repeat(64));
    }
  });
});

describe('the WI422 rollover prepared before the upgrade',()=>{
  // The original prepare committed before /reset, which saved no stand-in or target in the plan.
  const ref='b'.repeat(64),source='original',reset='reset',target='reserved-successor';
  function production({current=reset,liveCurrent=false,lastActivity=Date.parse('2026-11-12T01:31:49.367Z')+798}={}){
    const state:any={poolKey:'owner:pulse',agentId:'pulse',runtime:'cc',sessionId:current,lastActivity,status:'active',
      turnCount:0,maxTurns:100,
      forcedSessionResets:[{sessionId:'earlier-session',resetAt:'2026-10-05T05:35:45.776Z'},
        {sessionId:source,resetAt:'2026-11-12T01:31:49.367Z'}],
      pendingNativeRollover:{ref,sourceSessionId:source,runtime:'cc'}};
    let live:any=liveCurrent?{sessionId:current,state:'ready',runtime:'cc',process:{pid:103}}:undefined;
    const dispatched=new Set<string>();
    const runtime={get:vi.fn(()=>live),kill:vi.fn(async()=>{live=undefined;}),
      spawn:vi.fn(async(config:any)=>{live={sessionId:config.sessionId,state:'ready',runtime:config.runtime,process:{pid:104}};return live;}),
      sendIdempotent:vi.fn(async(_key:string,_message:any,id:string)=>{dispatched.add(id);})};
    const stateManager={getSession:()=>state,updateSession:(_key:string,patch:any)=>Object.assign(state,patch),
      flushStrict:vi.fn()} as unknown as StateManager;
    let accepted=false;
    const control=vi.fn(async(request:any)=>{
      if(request.stage==='accept'){expect(live.sessionId).toBe(target);accepted=true;}
      return {status:'read_only',session_handover:{ref,wi:'wi_20261015_422',source_native_id:source,target_session_id:target,
        runtime:'cc',prepared:true,accepted,target_session_exists:live?.sessionId===target,target_bootstrap_observed:dispatched.size>0}};
    });
    const input={poolKey:'owner:pulse',agent:{id:'pulse',name:'Pulse',emoji:'P',workspace:'/workspace',runtime:'cc'} as AgentConfig,
      runtime:runtime as unknown as CommandRuntime,stateManager,channel:'telegram' as const,control};
    return {input,runtime,control,state,dispatched,stateManager};
  }

  it('replaces nothing on its own: the pre-upgrade /reset left no binding of old and new session',async()=>{
    const f=production({liveCurrent:true});
    await expect(rolloverNativeSession(f.input)).rejects.toThrow('native_rollover_conversation_changed');
    expect(f.runtime.kill).not.toHaveBeenCalled();expect(f.runtime.spawn).not.toHaveBeenCalled();
    expect(f.state.pendingNativeRollover).toEqual({ref,sourceSessionId:source,runtime:'cc',targetSessionId:target});
  });

  it('does not take a session opened by /new 30 s after the reset',async()=>{
    const f=production({current:'opened-by-new',liveCurrent:true,lastActivity:Date.parse('2026-11-12T01:32:19.367Z')});
    await expect(rolloverNativeSession(f.input)).rejects.toThrow('native_rollover_conversation_changed');
    expect(f.runtime.kill).not.toHaveBeenCalled();
  });

  it.each([false,true])('a human /wi rollover names the stand-in; the original request then accepts its reserved successor (live: %s)',
    async liveCurrent=>{
    const f=production({liveCurrent});
    const result=await rolloverNativeSession({...f.input,resume:{ref,wi:'wi_20261015_422',isCurrent:()=>true}});
    expect(result.session_handover?.accepted).toBe(true);
    expect(f.control.mock.calls.map(([r])=>r.stage)).toEqual(['inspect','accept','inspect']);
    expect(f.control.mock.calls.every(([r])=>r.ref===ref)).toBe(true);
    expect(f.runtime.kill).toHaveBeenCalledTimes(liveCurrent?1:0);
    expect(f.runtime.spawn.mock.calls.map(([c])=>[c.sessionId,c.nativeHandoverRef])).toEqual([[target,ref]]);
    expect(f.state.sessionId).toBe(target);
    expect(f.state.pendingNativeRollover).toBeUndefined();
    expect(f.state.nativeSessionHistory.at(-1)).toMatchObject({sessionId:reset,rolloverRef:ref});
    expect([...f.dispatched]).toEqual(['operation_v1_native_rollover_'+ref]);
  });

  it('never names a session that holds or enters a WI',async()=>{
    for(const patch of [{activeWorkItemRuntimeBinding:{workItemId:'wi_other',sessionId:reset,runtime:'cc'}},
      {pendingWorkItemEntry:{workItemId:'wi_other',sessionId:reset,state:'prepared'}}]){
      const f=production();Object.assign(f.state,patch);
      await expect(rolloverNativeSession({...f.input,resume:{ref,wi:'wi_20261015_422',isCurrent:()=>true}}))
        .rejects.toThrow('native_rollover_persisted_conversation_changed');
      expect(f.state.pendingNativeRollover.standInSessionId).toBeUndefined();
    }
  });

  it('does not bind or spawn the successor if a newer input arrives while stopping the stand-in',async()=>{
    const f=production({liveCurrent:true});
    let current=true;
    f.runtime.kill.mockImplementationOnce(async()=>{current=false;});
    await expect(rolloverNativeSession({...f.input,resume:{ref,wi:'wi_20261015_422',isCurrent:()=>current}}))
      .rejects.toThrow('superseded');
    expect(f.state.sessionId).toBe(reset);
    expect(f.state.pendingNativeRollover.ref).toBe(ref);
    expect(f.runtime.spawn).not.toHaveBeenCalled();
    expect(f.control.mock.calls.map(([request])=>request.stage)).toEqual(['inspect']);
  });
});

describe('an Agent-requested native session rollover',()=>{
  it('runs the same fenced handover and keeps the agent origin on the plan',async()=>{
    const f=fixture();
    const seen:any[]=[];
    const control=vi.fn(async(request:any)=>{seen.push(f.state.pendingNativeRollover?.origin);return f.input.control(request);});
    expect((await rolloverNativeSession({...f.input,control,origin:'agent'})).session_handover?.accepted).toBe(true);
    expect(seen[0]).toBe('agent');
    expect(f.state.sessionId).toBe('target');
    expect(f.state.pendingNativeRollover).toBeUndefined();
  });

  it('a core refusal of the request clears the plan and leaves the source conversation running',async()=>{
    const f=fixture();
    const control=vi.fn(async(request:any)=>request.stage==='prepare'
      ?{status:'rejected',error:{code:'domain_conflict',retryable:false},session_handover:{prepared:false}}
      :{status:'rejected',error:{code:'source_unavailable'}});
    const result=await rolloverNativeSession({...f.input,control:control as any,origin:'agent'});
    expect(result.retiredUnprepared).toBe(true);
    expect(f.state.pendingNativeRollover).toBeUndefined();
    expect(f.runtime.kill).not.toHaveBeenCalled();
    expect(f.state.sessionId).toBe('source');
  });

  it.each([['no instance',undefined],['a dead instance',{sessionId:'source',state:'dead'}]])(
    'after a Relay restart leaves the persisted source with %s, recovers it and runs the fenced handover',async(_name,gone)=>{
    const f=fixture();
    f.runtime.get.mockReturnValueOnce(gone as any);
    const result=await rolloverNativeSession({...f.input,origin:'agent',sourceNativeId:'source'});
    expect(result.session_handover?.accepted).toBe(true);
    expect(f.runtime.spawn.mock.calls.map(([config])=>config.sessionId)).toEqual(['source','target']);
    expect(f.control.mock.calls.find(([r])=>r.stage==='prepare')?.[0].pid).toBe(102);
    expect(f.state.sessionId).toBe('target');
  });

  it('a persisted session that no longer names the source starts nothing',async()=>{
    const f=fixture();
    f.runtime.get.mockReturnValueOnce(undefined);
    await expect(rolloverNativeSession({...f.input,origin:'agent',sourceNativeId:'other'}))
      .rejects.toThrow('native_rollover_requires_idle_original_session');
    expect(f.state.pendingNativeRollover).toBeUndefined();
    expect(f.runtime.spawn).not.toHaveBeenCalled();
    expect(f.control).not.toHaveBeenCalled();
  });

  it('a retryable refusal keeps the plan for the same request',async()=>{
    const f=fixture();
    const control=vi.fn(async()=>({status:'rejected',error:{code:'ledger_unavailable',retryable:true}}));
    await rolloverNativeSession({...f.input,control:control as any,origin:'agent'});
    expect(f.state.pendingNativeRollover?.ref).toBe(f.input.ref);
    expect(f.runtime.kill).not.toHaveBeenCalled();
  });
});

describe('agy session rollover',()=>{
  it('names both agy conversations, binds the successor to the WI and accepts it after its bootstrap turn',async()=>{
    const poolKey='human:asobi',ref='b'.repeat(64);
    const state:PersistedSession={poolKey,agentId:'asobi',runtime:'agy',sessionId:'source',
      agyConversation:{sessionId:'source',conversationId:'agy-source'},status:'active',lastActivity:1,turnCount:1,maxTurns:100};
    let live:any={sessionId:'source',state:'idle',runtime:'agy',agyConversationId:'agy-source'};
    const sent:any[]=[];
    const runtime={get:vi.fn(()=>live),kill:vi.fn(async()=>{live=undefined;}),
      spawn:vi.fn(async(config:any)=>{live={sessionId:config.sessionId,state:'idle',runtime:'agy'};return live;}),
      bindRuntimeUsage:vi.fn(),
      // The bootstrap turn makes agy name the successor's conversation.
      sendIdempotent:vi.fn(async(_key:string,message:any)=>{sent.push(message);live.agyConversationId='agy-successor';})};
    const stateManager={getSession:()=>state,updateSession:(_key:string,patch:any)=>Object.assign(state,patch),
      flushStrict:vi.fn()} as unknown as StateManager;
    let prepared=false,accepted=false;
    const control=vi.fn(async(request:any)=>{
      if(request.stage==='prepare')prepared=true;
      if(request.stage==='accept')accepted=true;
      return {status:'read_only',start_card:{latest_checkpoint:'下一步：\n开 PR'},session_handover:{ref,wi:'wi_20261122_053',source_native_id:'agy-source',
        target_session_id:'target',runtime:'agy',prepared,accepted,target_session_exists:sent.length>0,
        target_bootstrap_observed:sent.length>0}};
    });
    const input={poolKey,ref,agent:{id:'asobi',name:'Asobi',emoji:'A',workspace:'/workspace',runtime:'agy'} as AgentConfig,
      runtime:runtime as unknown as CommandRuntime,stateManager,channel:'telegram' as const,control};
    const first=await rolloverNativeSession(input);
    expect(control.mock.calls.find(([r])=>r.stage==='prepare')![0]).toEqual({stage:'prepare',ref,native_id:'agy-source',tenant:poolKey});
    // No conversation before the bootstrap turn: nothing to accept yet; the handover waits.
    expect(first.session_handover?.accepted).toBe(false);
    expect(state.agyWorkItemBinding).toMatchObject({sessionId:'target',usageBinding:{work_item_id:'wi_20261122_053',runtime:'agy'}});
    expect(runtime.bindRuntimeUsage).toHaveBeenCalledTimes(1);
    expect(sent[0].content).toContain('[Host continuation operation: '+ref+']');
    expect(sent[0].content).toContain('只读用 `harness-native inspect --wi <WI>`（不用 resume');
    expect(sent[0].content).not.toContain('harness-native resume');
    // The prepared readback's checkpoint is inlined: agy reads it without a kernel call.
    expect(sent[0].content).toContain('最新检查点：下一步： 开 PR\n');
    expect(sent[0].content).toContain('cd <字面绝对路径> && git commit --no-verify -m');
    expect(sent[0].content).not.toContain('with pulse_work_item');
    expect(state.pendingNativeRollover?.ref).toBe(ref);

    const second=await rolloverNativeSession({...input,ref:undefined});
    expect(control.mock.calls.find(([r])=>r.stage==='accept')![0]).toEqual({stage:'accept',ref,native_id:'agy-successor',tenant:poolKey});
    expect(second.session_handover?.accepted).toBe(true);
    expect(state.pendingNativeRollover).toBeUndefined();
    expect(sent).toHaveLength(1);
    expect(runtime.bindRuntimeUsage).toHaveBeenCalledTimes(1);
  });
});

describe('agy rollover retry after a lost bootstrap',()=>{
  it('a denied accept keeps the prepared checkpoint, clipped mark included, in the resent prompt',async()=>{
    const poolKey='human:asobi',ref='c'.repeat(64);
    const state:PersistedSession={poolKey,agentId:'asobi',runtime:'agy',sessionId:'source',
      agyConversation:{sessionId:'source',conversationId:'agy-source'},status:'active',lastActivity:1,turnCount:1,maxTurns:100};
    let live:any={sessionId:'source',state:'idle',runtime:'agy',agyConversationId:'agy-source'};
    const sent:any[]=[];
    const runtime={get:vi.fn(()=>live),kill:vi.fn(async()=>{live=undefined;}),
      spawn:vi.fn(async(config:any)=>{live={sessionId:config.sessionId,state:'idle',runtime:'agy'};return live;}),
      bindRuntimeUsage:vi.fn(),
      // The first send starts agy's conversation, but its delivery is lost: the core never sees the bootstrap.
      sendIdempotent:vi.fn(async(_key:string,message:any)=>{sent.push(message);live.agyConversationId='agy-successor';
        if(sent.length===1)throw new Error('dispatch lost');})};
    const stateManager={getSession:()=>state,updateSession:(_key:string,patch:any)=>Object.assign(state,patch),
      flushStrict:vi.fn()} as unknown as StateManager;
    let prepared=false;
    const control=vi.fn(async(request:any)=>{
      if(request.stage==='prepare')prepared=true;
      if(request.stage==='accept')return {status:'unknown',error:{code:'source_unavailable'}};
      return {status:'read_only',start_card:{latest_checkpoint:'下一步：开 PR',latest_checkpoint_truncated:true},
        session_handover:{ref,wi:'wi_20261122_053',source_native_id:'agy-source',target_session_id:'target',runtime:'agy',
          prepared,accepted:false,target_session_exists:sent.length>0,target_bootstrap_observed:false}};
    });
    const input={poolKey,ref,agent:{id:'asobi',name:'Asobi',emoji:'A',workspace:'/workspace',runtime:'agy'} as AgentConfig,
      runtime:runtime as unknown as CommandRuntime,stateManager,channel:'telegram' as const,control};
    await expect(rolloverNativeSession(input)).rejects.toThrow('dispatch lost');
    await rolloverNativeSession({...input,ref:undefined});
    expect(control.mock.calls.map(([r])=>r.stage)).toContain('accept');
    expect(sent).toHaveLength(2);
    for(const message of sent){
      expect(message.content).toContain('最新检查点（已截断，全文用 harness-native inspect --wi wi_20261122_053 读）：下一步：开 PR\n');
    }
  });
});

describe('agy source an Agent asked to roll over after a restart',()=>{
  it('knows the persisted source by its agy conversation and recovers it for prepare',async()=>{
    const poolKey='human:asobi',ref='e'.repeat(64);
    const state:PersistedSession={poolKey,agentId:'asobi',runtime:'agy',sessionId:'source',
      agyConversation:{sessionId:'source',conversationId:'agy-source'},status:'active',lastActivity:1,turnCount:1,maxTurns:100};
    let live:any;
    const runtime={get:vi.fn(()=>live),kill:vi.fn(async()=>{live=undefined;}),
      // The agy runtime reopens the conversation saved for the same session.
      spawn:vi.fn(async(config:any)=>{live={sessionId:config.sessionId,state:'idle',runtime:'agy',
        ...(config.sessionId==='source'?{agyConversationId:'agy-source'}:{})};return live;}),
      bindRuntimeUsage:vi.fn(),sendIdempotent:vi.fn(async()=>{})};
    const stateManager={getSession:()=>state,updateSession:(_key:string,patch:any)=>Object.assign(state,patch),
      flushStrict:vi.fn()} as unknown as StateManager;
    const control=vi.fn(async()=>({status:'rejected',error:{code:'fixture_stop'}}));
    await rolloverNativeSession({poolKey,ref,agent:{id:'asobi',name:'Asobi',emoji:'A',workspace:'/workspace',runtime:'agy'} as AgentConfig,
      runtime:runtime as unknown as CommandRuntime,stateManager,channel:'telegram' as const,control:control as any,
      origin:'agent',sourceNativeId:'agy-source'});
    expect(runtime.spawn.mock.calls[0]![0].sessionId).toBe('source');
    expect((control.mock.calls as any[]).find(([r])=>r.stage==='prepare')![0]).toEqual({stage:'prepare',ref,native_id:'agy-source',tenant:poolKey});
  });
});

describe('agy successor rebuilt after a restart',()=>{
  it('starts with the WI binding already saved for it, so its turns and Host receipts keep the WI',async()=>{
    const poolKey='human:asobi',ref='d'.repeat(64);
    const state:PersistedSession={poolKey,agentId:'asobi',runtime:'agy',sessionId:'source',
      agyConversation:{sessionId:'source',conversationId:'agy-source'},status:'active',lastActivity:1,turnCount:1,maxTurns:100};
    let live:any={sessionId:'source',state:'idle',runtime:'agy',agyConversationId:'agy-source'};
    const sent:any[]=[];
    const runtime={get:vi.fn(()=>live),kill:vi.fn(async()=>{live=undefined;}),
      spawn:vi.fn(async(config:any)=>{live={sessionId:config.sessionId,state:'idle',runtime:'agy',
        computeCostBinding:config.computeCostBinding,...(sent.length?{agyConversationId:'agy-successor'}:{})};return live;}),
      bindRuntimeUsage:vi.fn((_k:string,binding:any)=>{live.computeCostBinding=binding;}),
      sendIdempotent:vi.fn(async(_key:string,message:any)=>{sent.push(message);live.agyConversationId='agy-successor';})};
    const stateManager={getSession:()=>state,updateSession:(_key:string,patch:any)=>Object.assign(state,patch),
      flushStrict:vi.fn()} as unknown as StateManager;
    let prepared=false,accepted=false;
    const control=vi.fn(async(request:any)=>{
      if(request.stage==='prepare')prepared=true;
      if(request.stage==='accept')accepted=true;
      return {status:'read_only',session_handover:{ref,wi:'wi_20261122_053',source_native_id:'agy-source',
        target_session_id:'target',runtime:'agy',prepared,accepted,target_session_exists:sent.length>0,
        target_bootstrap_observed:sent.length>0}};
    });
    const input={poolKey,ref,agent:{id:'asobi',name:'Asobi',emoji:'A',workspace:'/workspace',runtime:'agy'} as AgentConfig,
      runtime:runtime as unknown as CommandRuntime,stateManager,channel:'telegram' as const,control};
    await rolloverNativeSession(input);
    const saved=state.agyWorkItemBinding!.usageBinding;
    expect(state.pendingNativeRollover?.ref).toBe(ref);
    // Relay restarts before the successor is accepted: no process, the binding is on disk.
    live=undefined;
    const second=await rolloverNativeSession({...input,ref:undefined});
    expect(runtime.spawn).toHaveBeenCalledTimes(2);
    expect((runtime.spawn.mock.calls[1] as any)[0]).toMatchObject({sessionId:'target',resume:true,computeCostBinding:saved});
    expect(live.computeCostBinding).toBe(saved);
    expect(runtime.bindRuntimeUsage).toHaveBeenCalledTimes(1);
    expect(second.session_handover?.accepted).toBe(true);
  });
});

describe('agy successor binding write failure',()=>{
  it('a binding that could not be saved is bound again on the next pass, live process included',async()=>{
    const poolKey='human:asobi',ref='f'.repeat(64);
    const state:PersistedSession={poolKey,agentId:'asobi',runtime:'agy',sessionId:'source',
      agyConversation:{sessionId:'source',conversationId:'agy-source'},status:'active',lastActivity:1,turnCount:1,maxTurns:100};
    let live:any={sessionId:'source',state:'idle',runtime:'agy',agyConversationId:'agy-source'};
    const sent:any[]=[];
    const runtime={get:vi.fn(()=>live),kill:vi.fn(async()=>{live=undefined;}),
      spawn:vi.fn(async(config:any)=>{live={sessionId:config.sessionId,state:'idle',runtime:'agy'};return live;}),
      bindRuntimeUsage:vi.fn(),
      sendIdempotent:vi.fn(async(_key:string,message:any)=>{sent.push(message);live.agyConversationId='agy-successor';})};
    let binds=0;
    const stateManager={getSession:()=>state,updateSession:(_key:string,patch:any)=>Object.assign(state,patch),
      // The binding's write (the second strict flush after the plan) fails once.
      flushStrict:vi.fn(()=>{if('agyWorkItemBinding' in state&&state.agyWorkItemBinding&&binds++===0)throw new Error('EIO');})} as unknown as StateManager;
    let prepared=false,accepted=false;
    const control=vi.fn(async(request:any)=>{
      if(request.stage==='prepare')prepared=true;
      if(request.stage==='accept')accepted=true;
      return {status:'read_only',session_handover:{ref,wi:'wi_20261122_053',source_native_id:'agy-source',
        target_session_id:'target',runtime:'agy',prepared,accepted,target_session_exists:sent.length>0,
        target_bootstrap_observed:sent.length>0}};
    });
    const input={poolKey,ref,agent:{id:'asobi',name:'Asobi',emoji:'A',workspace:'/workspace',runtime:'agy'} as AgentConfig,
      runtime:runtime as unknown as CommandRuntime,stateManager,channel:'telegram' as const,control};
    await expect(rolloverNativeSession(input)).rejects.toThrow('EIO');
    expect(state.agyWorkItemBinding).toBeUndefined();
    expect(runtime.bindRuntimeUsage).not.toHaveBeenCalled();
    expect(sent).toHaveLength(0);
    await rolloverNativeSession({...input,ref:undefined});
    expect(state.agyWorkItemBinding).toMatchObject({sessionId:'target',usageBinding:{work_item_id:'wi_20261122_053'}});
    expect(runtime.bindRuntimeUsage).toHaveBeenCalledTimes(1);
    expect(sent).toHaveLength(1);
  });
});

describe('rollover of a session a /wi switch saved',()=>{
  it('the successor keeps the source runtime on later launches, whatever the channel prefers',async()=>{
    const poolKey='human:asobi',ref='c'.repeat(64);
    // The channel runs cc; the conversation stands on an agy session /wi switch returned to.
    const state:PersistedSession={poolKey,agentId:'asobi',runtime:'agy',sessionId:'source',
      agyConversation:{sessionId:'source',conversationId:'agy-source'},status:'active',lastActivity:1,turnCount:1,maxTurns:100,
      workItemSessions:{wi_20261122_053:{at:'t',unit:{sessionId:'source',runtime:'agy'}},
        wi_20261122_001:{at:'t',unit:{sessionId:'cc-session',runtime:'cc'}}}};
    let live:any={sessionId:'source',state:'idle',runtime:'agy',agyConversationId:'agy-source'};
    const sent:any[]=[];
    const runtime={get:vi.fn(()=>live),kill:vi.fn(async()=>{live=undefined;}),
      spawn:vi.fn(async(config:any)=>{live={sessionId:config.sessionId,state:'idle',runtime:config.runtime};return live;}),
      bindRuntimeUsage:vi.fn(),
      sendIdempotent:vi.fn(async(_key:string,message:any)=>{sent.push(message);live.agyConversationId='agy-successor';})};
    const stateManager={getSession:()=>state,updateSession:(_key:string,patch:any)=>Object.assign(state,patch),
      flushStrict:vi.fn()} as unknown as StateManager;
    let prepared=false;
    const control=vi.fn(async(request:any)=>{
      if(request.stage==='prepare')prepared=true;
      return {status:'read_only',session_handover:{ref,wi:'wi_20261122_053',source_native_id:'agy-source',
        target_session_id:'target',runtime:'agy',prepared,accepted:false,target_session_exists:sent.length>0,
        target_bootstrap_observed:sent.length>0}};
    });
    const agent={id:'asobi',name:'Asobi',emoji:'A',workspace:'/workspace',runtime:'cc',conversationRuntimePreference:['cc']} as AgentConfig;
    await rolloverNativeSession({poolKey,ref,agent,runtime:runtime as unknown as CommandRuntime,stateManager,channel:'telegram',control});
    expect(state.sessionId).toBe('target');
    expect(state.workItemSessions!.wi_20261122_053!.unit).toEqual({sessionId:'target',runtime:'agy'});
    expect(state.workItemSessions!.wi_20261122_001!.unit.sessionId).toBe('cc-session');
    const launch=conversationLaunch({poolKey,agent,session:state,channel:'telegram',intent:'inbound'});
    expect(launch).toMatchObject({sessionId:'target',runtime:'agy',conversationRuntimePreference:['agy']});
  });
});


describe('rollover cancellation boundaries',()=>{
  it('rejects an unreturned inspect promptly and cannot rewrite the reset session when it arrives late',async()=>{
    const f=fixture();
    let release!:(value:any)=>void;
    const delayed=new Promise<any>(resolve=>{release=resolve;});
    const original=f.control.getMockImplementation()!;
    f.control.mockImplementationOnce(()=>delayed);
    const operation=rolloverNativeSession(f.input);
    const stopped=expect(operation).rejects.toThrow('native_rollover_recovery_cancelled');
    cancelNativeRollover(f.input.runtime,f.input.poolKey);
    await stopped;
    f.state.sessionId='reset-native';
    const binding={sessionId:'reset-native',workItemId:'wi_new'};
    (f.state as any).activeWorkItemRuntimeBinding=binding;
    release(await original({stage:'inspect'}));
    await new Promise(resolve=>setTimeout(resolve,0));
    expect(f.state.sessionId).toBe('reset-native');
    expect((f.state as any).activeWorkItemRuntimeBinding).toEqual(binding);
    expect(f.runtime.spawn).not.toHaveBeenCalled();
    expect(f.state.pendingNativeRollover?.ref).toBe(f.input.ref);
  });

  it('does not attach a fresh retry to an explicitly cancelled operation at the same address',async()=>{
    const f=fixture();
    let release!:(value:any)=>void;
    const delayed=new Promise<any>(resolve=>{release=resolve;});
    f.control.mockImplementationOnce(()=>delayed);
    const first=rolloverNativeSession(f.input);
    const stopped=expect(first).rejects.toThrow('native_rollover_recovery_cancelled');
    cancelNativeRollover(f.input.runtime,f.input.poolKey);
    const second=rolloverNativeSession({...f.input,ref:undefined});
    await stopped;
    expect((await second).session_handover?.accepted).toBe(true);
    release({status:'unknown'});
    await new Promise(resolve=>setTimeout(resolve,0));
    expect(f.state.sessionId).toBe('target');
    expect(f.dispatched.size).toBe(1);
  });
});
