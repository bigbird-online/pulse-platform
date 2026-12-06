import {describe,it,expect,vi} from 'vitest';
import {mkdtempSync,rmSync,readFileSync,writeFileSync,realpathSync,symlinkSync} from 'node:fs';
import {join} from 'node:path';
import {tmpdir} from 'node:os';
import {allocatedWorkspaces,dispatchNativeWorkItemCommand,nativeChannelReply,nodeWorkItemCore,readNativeChannel,settleWiSwitch,START_CHECKPOINT_LIMIT,startCard,switchContinuation,workItemFacts} from '../src/native-work-item-command.js';
import {invalidateHumanInput,recordHumanInput} from '../src/scl-human-decision.js';
import {humanMessageProof} from '../src/collaboration-capture.js';
import {NAMED_REQUEST_WI,SESSION_WI_REMINDER,withSessionWiReminder} from '../src/session-wi-guard.js';
import {AGY_NO_CONVERSATION} from '../src/agy-work-item.js';
import {nativeCoreFixture} from './helpers/native-work-item-core.js';
import {isolateHumanDecisions} from './helpers/scl-human-decision.js';
import type {AgentConfig} from '../src/types.js';
import type {CommandRuntime} from '../src/commands.js';
isolateHumanDecisions();

describe('runtime independent original channel commands',()=>{
  it('fails explicitly without an installed native core and never records or controls',async()=>{
    vi.stubEnv('RELAY_PI_RUNTIME_MANIFEST_PATH','');
    const control=vi.fn(),acquire=vi.fn(async()=>'human:pulse');
    await expect(dispatchNativeWorkItemCommand({agent:{id:'pulse',runtime:'pi'} as AgentConfig,
      source:{channel:'telegram',eventId:'no-core',humanRef:'human',message:'/wi status wi_original'},
      poolKey:'human:pulse',runtime:{get:()=>undefined} as unknown as CommandRuntime,acquire,control}))
      .rejects.toThrow('native_work_item_core_unavailable');
    expect(acquire).not.toHaveBeenCalled();expect(control).not.toHaveBeenCalled();
  });
  for(const channel of ['telegram','feishu'] as const)for(const runtime of ['cc','pi','codex'] as const){
    it(channel+' '+runtime+' executes once through core without a model message',async()=>{
      const dir=mkdtempSync(join(tmpdir(),'core-channel-'));
      try {
        vi.stubEnv('RELAY_PI_RUNTIME_MANIFEST_PATH',nativeCoreFixture(dir));
        const source={channel,eventId:'original',humanRef:'human',message:'/wi cancel wi_original'};
        const poolKey='human:pulse';
        const live={runtime,sessionId:'original',codexThreadId:runtime==='codex'?'native-codex':undefined,
          state:'ready',...(runtime!=='codex'?{process:{pid:101}}:{})};
        const pool={get:()=>live,send:vi.fn()};
        const control=vi.fn(async(request:any)=>({status:'local_committed',request_id:'channel.'+request.ref,
          work_item:{id:'wi_original',business_progress:'terminated'},result:{current_observation:{terminal:{termination:'cancelled'}}}}));
        const reply=vi.fn();
        const input={agent:{id:'pulse',runtime} as AgentConfig,source,poolKey,runtime:pool as unknown as CommandRuntime,
          acquire:async()=>poolKey,control,reply};
        await dispatchNativeWorkItemCommand(input);await dispatchNativeWorkItemCommand(input);
        expect(pool.send).not.toHaveBeenCalled();
        expect(control.mock.calls[0]).toEqual(control.mock.calls[1]);
        const request=control.mock.calls[0][0];
        expect(request).toEqual(runtime==='codex'?{ref:expect.any(String),native_id:'native-codex',tenant:poolKey}
          :{ref:expect.any(String),pid:101});
        expect(reply).toHaveBeenCalledWith(expect.stringContaining('cancelled'));
        const original=JSON.parse(readFileSync(join(process.env.PULSE_CORE_HUMAN_INPUTS!,request.ref+'.json'),'utf8'));
        expect(original.source).toEqual(source);
        input.acquire=async()=>{recordHumanInput({...source,eventId:'later',message:'new input'},poolKey);return poolKey;};
        await expect(dispatchNativeWorkItemCommand(input)).rejects.toThrow('superseded');
        expect(control).toHaveBeenCalledTimes(2);
      } finally {rmSync(dir,{recursive:true,force:true});}
    });
  }
  it('runs a /wi decide the human sent even after /stop or a later message',async()=>{
    const dir=mkdtempSync(join(tmpdir(),'core-decide-'));
    try {
      vi.stubEnv('RELAY_PI_RUNTIME_MANIFEST_PATH',nativeCoreFixture(dir));
      const source={channel:'telegram' as const,eventId:'decide',humanRef:'human',message:'/wi decide wi_explore v1 S2 选 S2'};
      const poolKey='human:pulse';
      const pool={get:()=>({runtime:'cc',sessionId:'original',state:'ready',process:{pid:101}}),send:vi.fn()};
      const control=vi.fn(async(request:any)=>({status:'local_committed',request_id:'channel.'+request.ref,
        work_item:{id:'wi_explore',business_progress:'active'}}));
      // /stop clears the input boundary; a later message moves it. Neither withdraws the decision.
      for(const later of [()=>invalidateHumanInput(poolKey),
        ()=>{recordHumanInput({...source,eventId:'later',message:'先停一下'},poolKey);}]){
        await dispatchNativeWorkItemCommand({agent:{id:'pulse',runtime:'cc'} as AgentConfig,source,poolKey,
          runtime:pool as unknown as CommandRuntime,acquire:async()=>{later();return poolKey;},control,reply:vi.fn()});
      }
      expect(control).toHaveBeenCalledTimes(2);
      expect(pool.send).not.toHaveBeenCalled();
    } finally {rmSync(dir,{recursive:true,force:true});}
  });
  it('hands a /wi decide straight to the core and passes its refusal code and usage through',async()=>{
    const dir=mkdtempSync(join(tmpdir(),'core-decide-refused-'));
    try {
      vi.stubEnv('RELAY_PI_RUNTIME_MANIFEST_PATH',nativeCoreFixture(dir));
      const usage='Expected /wi decide WI vN STONE CONCLUSION: the map version you saw, the stone and your decision';
      const source={channel:'telegram' as const,eventId:'decide-unnamed',humanRef:'human',message:'/wi decide v1 S2 选 S2'};
      const poolKey='human:pulse';
      const pool={get:()=>({runtime:'cc',sessionId:'original',state:'ready',process:{pid:101}}),send:vi.fn()};
      const control=vi.fn(async(request:any)=>({status:'rejected',request_id:'channel.'+request.ref,
        error:{code:'invalid_input',reason:usage}}));
      const reply=vi.fn();
      await dispatchNativeWorkItemCommand({agent:{id:'pulse',runtime:'cc'} as AgentConfig,source,poolKey,
        runtime:pool as unknown as CommandRuntime,acquire:async()=>poolKey,control,reply});
      expect(control.mock.calls.map(([request]:any)=>request.phase)).toEqual([undefined]);
      expect(reply).toHaveBeenCalledWith(expect.stringContaining('invalid_input'));
      expect(reply).toHaveBeenCalledWith(expect.stringContaining(usage));
    } finally {rmSync(dir,{recursive:true,force:true});}
  });
  it('names an idle agy conversation by its agy conversation id, binds its usage and hands over without tools',async()=>{
    const dir=mkdtempSync(join(tmpdir(),'core-agy-'));
    try {
      vi.stubEnv('RELAY_PI_RUNTIME_MANIFEST_PATH',nativeCoreFixture(dir));
      const source={channel:'telegram' as const,eventId:'agy-continue',humanRef:'human',message:'/wi continue wi_20261122_053'};
      const poolKey='human:asobi';
      const live:any={runtime:'agy',sessionId:'relay-session',agyConversationId:'90c20de2-5130-4f23-8fec-13c4dfc64d95',state:'idle'};
      const state:any={poolKey,agentId:'asobi',sessionId:'relay-session',runtime:'agy'};
      const stateManager={getSession:()=>state,updateSession:(_k:string,patch:any)=>Object.assign(state,patch),flushStrict:vi.fn()};
      const bindRuntimeUsage=vi.fn();
      const pool={get:()=>live,send:vi.fn(async()=>{}),bindRuntimeUsage};
      const control=vi.fn(async(request:any)=>({status:'local_committed',request_id:'channel.'+request.ref,
        work_item:{id:'wi_20261122_053',business_progress:'active'}}));
      const reply=vi.fn();
      await dispatchNativeWorkItemCommand({agent:{id:'asobi',runtime:'agy'} as unknown as AgentConfig,source,poolKey,
        runtime:pool as unknown as CommandRuntime,stateManager:stateManager as never,acquire:async()=>poolKey,control,reply});
      // The core sees agy's own conversation, never the Relay session.
      expect(control).toHaveBeenCalledWith({ref:expect.any(String),native_id:'90c20de2-5130-4f23-8fec-13c4dfc64d95',tenant:poolKey});
      // Bound to the conversation the core recognized.
      expect(state.agyWorkItemBinding).toMatchObject({sessionId:'relay-session',conversationId:'90c20de2-5130-4f23-8fec-13c4dfc64d95',
        usageBinding:{work_item_id:'wi_20261122_053',agent_id:'asobi',runtime:'agy',phase:'conversation'}});
      expect(bindRuntimeUsage).toHaveBeenCalledWith(poolKey,state.agyWorkItemBinding.usageBinding);
      expect(pool.send).toHaveBeenCalledTimes(1);
      const message=(pool.send.mock.calls[0] as any)[1];
      expect(message.content).toMatch(/^接手 wi_20261122_053[：。]/);
      expect(message.content).toContain('本运行时（agy）没有 pulse_work_item 工具，内核操作在终端用 `harness-native`');
      expect(message.content).toContain('每个提交单独一步执行 `cd <字面绝对路径> && git commit --no-verify -m ...`，不加 -q');
      expect(message.content).not.toMatch(/请用 pulse_work_item|用 pulse_work_item 恢复/);
    } finally {rmSync(dir,{recursive:true,force:true});}
  });
  for(const runtimeId of ['agy','cc'] as const)
  it('a failed chat reply after a committed /wi continue still binds and instructs the '+runtimeId+' session',async()=>{
    const dir=mkdtempSync(join(tmpdir(),'core-continue-reply-'));
    try {
      vi.stubEnv('RELAY_PI_RUNTIME_MANIFEST_PATH',nativeCoreFixture(dir));
      const poolKey='human:asobi';
      const live:any=runtimeId==='agy'?{runtime:'agy',sessionId:'relay-session',agyConversationId:'conv-1',state:'idle'}
        :{runtime:'cc',sessionId:'relay-session',state:'ready',process:{pid:101}};
      const state:any={poolKey,agentId:'asobi',sessionId:'relay-session',runtime:runtimeId};
      const stateManager={getSession:()=>state,updateSession:(_k:string,patch:any)=>Object.assign(state,patch),flushStrict:vi.fn()};
      const pool={get:()=>live,send:vi.fn(async()=>{}),bindRuntimeUsage:vi.fn()};
      const control=vi.fn(async(request:any)=>({status:'local_committed',request_id:'channel.'+request.ref,
        work_item:{id:'wi_20261122_053',business_progress:'active'}}));
      const reply=vi.fn(async()=>{throw new Error('telegram_unavailable');});
      await expect(dispatchNativeWorkItemCommand({agent:{id:'asobi',runtime:runtimeId} as unknown as AgentConfig,
        source:{channel:'telegram',eventId:'continue-reply-'+runtimeId,humanRef:'human',message:'/wi continue wi_20261122_053'},
        poolKey,runtime:pool as unknown as CommandRuntime,stateManager:stateManager as never,acquire:async()=>poolKey,control,reply}))
        .rejects.toThrow('telegram_unavailable');
      expect(pool.send).toHaveBeenCalledTimes(1);
      expect((pool.send.mock.calls[0] as any)[1].content).toMatch(/^接手 wi_20261122_053[：。]/);
      if(runtimeId==='agy'){
        expect(state.agyWorkItemBinding).toMatchObject({sessionId:'relay-session',usageBinding:{work_item_id:'wi_20261122_053'}});
        expect(pool.bindRuntimeUsage).toHaveBeenCalledTimes(1);
      }else expect(pool.bindRuntimeUsage).not.toHaveBeenCalled();
    } finally {rmSync(dir,{recursive:true,force:true});}
  });
  for(const command of ['/wi continue wi_draft','/wi switch wi_other','/wi rollover'])
  it('asks an agy session without a conversation for a first message before '+command,async()=>{
    const dir=mkdtempSync(join(tmpdir(),'core-agy-new-'));
    try {
      vi.stubEnv('RELAY_PI_RUNTIME_MANIFEST_PATH',nativeCoreFixture(dir));
      const source={channel:'telegram' as const,eventId:'agy-new-'+command,humanRef:'human',message:command};
      const poolKey='human:asobi';
      const pool={get:()=>({runtime:'agy',sessionId:'relay-session',state:'idle'}),send:vi.fn()};
      const control=vi.fn(),sessionControl=vi.fn(),reply=vi.fn();
      await dispatchNativeWorkItemCommand({agent:{id:'asobi',runtime:'agy'} as unknown as AgentConfig,source,poolKey,
        runtime:pool as unknown as CommandRuntime,acquire:async()=>poolKey,control,
        sessionControl:sessionControl as any,reply});
      expect(control).not.toHaveBeenCalled();expect(sessionControl).not.toHaveBeenCalled();
      expect(pool.send).not.toHaveBeenCalled();
      expect(reply).toHaveBeenCalledWith(AGY_NO_CONVERSATION);
    } finally {rmSync(dir,{recursive:true,force:true});}
  });
  for(const [command,error] of [['/wi wi_draft',false],['/wi continue wi_draft',false],['/wi wi_draft',true]] as const)
  it('hands '+command+(error?' after a rejection':'')+' to the Agent only when the core accepted it',async()=>{
    const dir=mkdtempSync(join(tmpdir(),'core-handoff-'));
    try {
      vi.stubEnv('RELAY_PI_RUNTIME_MANIFEST_PATH',nativeCoreFixture(dir));
      const source={channel:'feishu' as const,eventId:'take-'+command+error,humanRef:'human',message:command};
      const poolKey='human:emi';
      const pool={get:()=>({runtime:'cc',sessionId:'s',state:'ready',process:{pid:101}}),send:vi.fn()};
      const control=vi.fn(async(request:any)=>error
        ?{status:'rejected',error:{code:'authority_denied',reason:'denied'}}
        :{status:'local_committed',request_id:'channel.'+request.ref,work_item:{id:'wi_draft',business_progress:'active'}});
      await dispatchNativeWorkItemCommand({agent:{id:'emi',runtime:'cc'} as AgentConfig,source,poolKey,
        runtime:pool as unknown as CommandRuntime,acquire:async()=>poolKey,control,reply:vi.fn()});
      if(error){expect(pool.send).not.toHaveBeenCalled();return;}
      expect(pool.send).toHaveBeenCalledTimes(1);
      const [key,message]=pool.send.mock.calls[0];
      expect(key).toBe(poolKey);
      expect(message.content).toMatch(/^接手 wi_draft[：。]/);
      expect(message.content).toContain('Host human input reference: '+control.mock.calls[0][0].ref+'.');
    } finally {rmSync(dir,{recursive:true,force:true});}
  });
  it('hands /wi continue over as a start card with the title, latest checkpoint and execution right the core returned',async()=>{
    const dir=mkdtempSync(join(tmpdir(),'core-start-card-'));
    try {
      vi.stubEnv('RELAY_PI_RUNTIME_MANIFEST_PATH',nativeCoreFixture(dir));
      const source={channel:'feishu' as const,eventId:'card',humanRef:'human',message:'/wi continue wi_draft'};
      const poolKey='human:emi';
      const pool={get:()=>({runtime:'cc',sessionId:'s',state:'ready',process:{pid:101}}),send:vi.fn()};
      const control=vi.fn(async(request:any)=>({status:'local_committed',request_id:'channel.'+request.ref,
        work_item:{id:'wi_draft',business_progress:'active'},capabilities:[{name:'local_work',state:'available',reason:'current_grant'}],
        result:{current_observation:{title:'开工注入瘦身',records:[
          {kind:'CheckpointRecorded',record:{summary:'旧检查点'}},{kind:'WorkRecorded',record:{summary:'工作记录'}},
          {kind:'CheckpointRecorded',record:{summary:'下一步：补测试再开 PR'}},{kind:'WorkRecorded',record:{summary:'之后的工作'}}]}}}));
      await dispatchNativeWorkItemCommand({agent:{id:'emi',runtime:'cc'} as AgentConfig,source,poolKey,
        runtime:pool as unknown as CommandRuntime,acquire:async()=>poolKey,control,reply:vi.fn()});
      const content=pool.send.mock.calls[0][1].content as string;
      const card=content.slice(0,content.indexOf('\n\n[Host human input reference'));
      expect(card).toBe('接手 wi_draft：「开工注入瘦身」。\n原因：人类发了 /wi continue，要本会话接着做。\n'
        +'最新检查点：下一步：补测试再开 PR\n执行权：在本会话。\n不新建 WI。\n先声明本请求属于 WI wi_draft。');
      expect(content).not.toContain('channel.');
      expect(content).not.toContain('计划');
    } finally {rmSync(dir,{recursive:true,force:true});}
  });
  it('cards /wi continue from the core start_card: its grant after the move and its truncation mark win',async()=>{
    const dir=mkdtempSync(join(tmpdir(),'core-start-card-clipped-'));
    try {
      vi.stubEnv('RELAY_PI_RUNTIME_MANIFEST_PATH',nativeCoreFixture(dir));
      const source={channel:'feishu' as const,eventId:'card-clipped',humanRef:'human',message:'/wi continue wi_draft'};
      const poolKey='human:emi';
      const pool={get:()=>({runtime:'cc',sessionId:'s',state:'ready',process:{pid:101}}),send:vi.fn()};
      // harness cli.py: continue_here committed; capabilities were judged before the grant moved,
      // the start_card after it, and the core clipped a checkpoint Relay's folding makes short.
      const control=vi.fn(async(request:any)=>({status:'local_committed',request_id:'channel.'+request.ref,
        work_item:{id:'wi_draft',business_progress:'active'},
        capabilities:[{name:'local_work',state:'unavailable',reason:'held_by_same_agent_in_another_session'}],
        start_card:{title:'开工注入瘦身',latest_checkpoint:'下一步：补测试…',latest_checkpoint_truncated:true,local_work:'current_grant'}}));
      await dispatchNativeWorkItemCommand({agent:{id:'emi',runtime:'cc'} as AgentConfig,source,poolKey,
        runtime:pool as unknown as CommandRuntime,acquire:async()=>poolKey,control,reply:vi.fn()});
      const content=pool.send.mock.calls[0][1].content as string;
      expect(content).toContain('最新检查点（已截断，全文用 pulse_work_item resume 该 WI，读 result.latest_checkpoint）：下一步：补测试…\n');
      expect(content).toContain('执行权：在本会话。');
    } finally {rmSync(dir,{recursive:true,force:true});}
  });
  it('marks the /wi continue start card as naming its WI, so it gets no declaration reminder; pasted, the same text does',async()=>{
    const dir=mkdtempSync(join(tmpdir(),'core-start-card-named-'));
    try {
      vi.stubEnv('RELAY_PI_RUNTIME_MANIFEST_PATH',nativeCoreFixture(dir));
      const source={channel:'feishu' as const,eventId:'card-named',humanRef:'human',message:'/wi continue wi_20261122_002'};
      const poolKey='human:emi';
      const pool={get:()=>({runtime:'cc',sessionId:'s',state:'ready',process:{pid:101}}),send:vi.fn()};
      const control=vi.fn(async(request:any)=>({status:'local_committed',request_id:'channel.'+request.ref,
        work_item:{id:'wi_20261122_002',business_progress:'active'}}));
      await dispatchNativeWorkItemCommand({agent:{id:'emi',runtime:'cc'} as AgentConfig,source,poolKey,
        runtime:pool as unknown as CommandRuntime,acquire:async()=>poolKey,control,reply:vi.fn()});
      const message=pool.send.mock.calls[0][1];
      expect(message.content).toMatch(/^接手 wi_20261122_002[：。]/);
      // The card itself asks for the declaration, which is what lets the mark drop the reminder.
      expect(message.content).toContain('不新建 WI。\n先声明本请求属于 WI wi_20261122_002。');
      expect(message[NAMED_REQUEST_WI]).toBe('wi_20261122_002');
      // Marked on the same object: the human's provenance proof stays bound to it.
      expect(humanMessageProof(message)).toBeDefined();
      expect(withSessionWiReminder(message)).toBe(message);
      expect(withSessionWiReminder({type:'human',content:message.content}).content)
        .toBe(message.content+'\n\n'+SESSION_WI_REMINDER);
    } finally {rmSync(dir,{recursive:true,force:true});}
  });
  it('writes a start card that names the WI once, invents nothing and says how to read what Relay lacks',()=>{
    const card=startCard({verb:'接续',wi:'wi_20261129_036',reason:'你在前一会话用 request_rollover 请求换会话',grant:'unknown'});
    expect(card.split('wi_20261129_036')).toHaveLength(2);
    expect(card).toContain('用 pulse_work_item resume 该 WI，读 result.latest_checkpoint。');
    expect(card).toContain('执行权：未确认，按 pulse_work_item 开工判读核对。');
    expect(card).not.toMatch(/Preserve|outstanding|human decision|计划/);
    const long=startCard({verb:'接手',wi:'wi_20261129_036',title:'题'.repeat(200),checkpoint:'检'.repeat(500),
      reason:'人类发了 /wi continue，要本会话接着做',grant:{reason:'held_by_same_agent_in_another_session'}});
    expect(long).toContain('最新检查点：'+'检'.repeat(500)+'\n');
    const clipped=startCard({verb:'接续',wi:'wi_20261129_036',checkpoint:'长'.repeat(2000),reason:'r',grant:'unknown'});
    expect(clipped).toContain('最新检查点（已截断，全文用 pulse_work_item resume 该 WI，读 result.latest_checkpoint）：'
      +'长'.repeat(START_CHECKPOINT_LIMIT-1)+'…\n');
    // Code points, not UTF-16 units: 601 emoji are whole; a cut after 1198 汉字 never halves an emoji.
    const emoji=startCard({verb:'接续',wi:'wi_x',checkpoint:'😀'.repeat(601),reason:'r',grant:'held'});
    expect(emoji).toContain('最新检查点：'+'😀'.repeat(601)+'\n');
    const mixed=startCard({verb:'接续',wi:'wi_x',title:'题'.repeat(38)+'😀'.repeat(5),
      checkpoint:'汉'.repeat(1198)+'😀'.repeat(5),reason:'r',grant:'held'});
    expect(mixed).toContain('：'+'汉'.repeat(1198)+'😀…\n');
    expect(mixed).toContain('：「'+'题'.repeat(38)+'😀…」');
    expect(mixed).not.toMatch(/[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/);
    expect(long).toContain('执行权：不在本会话（local_work：held_by_same_agent_in_another_session），按 pulse_work_item 开工判读办。');
    expect(workItemFacts({result:{latest_checkpoint:{summary:'读回的检查点'},current_observation:{records:[
      {kind:'CheckpointRecorded',record:{summary:'更早'}}]}}})).toEqual({title:undefined,checkpoint:'读回的检查点',localWork:undefined});
    expect(workItemFacts(undefined)).toEqual({title:undefined,checkpoint:undefined,localWork:undefined});
  });
  it.each([
    {name:'same WI and observed bootstrap',wi:'wi_20261015_422',prepared:true,observed:true},
    {name:'a different WI',wi:'wi_other',prepared:true,observed:false},
    {name:'no committed preparation',wi:'wi_20261015_422',prepared:false,observed:false},
    {name:'bootstrap still unobserved',wi:'wi_20261015_422',prepared:true,observed:false},
  ])('reads back a re-issued /wi rollover with $name',async({wi,prepared,observed})=>{
    const dir=mkdtempSync(join(tmpdir(),'core-rollover-resume-'));
    try {
      vi.stubEnv('RELAY_PI_RUNTIME_MANIFEST_PATH',nativeCoreFixture(dir));
      const poolKey='human:pulse',ref='f'.repeat(64),originalWi='wi_20261015_422';
      const plan={ref,sourceSessionId:'source',runtime:'cc'};
      const state:any={poolKey,agentId:'pulse',sessionId:'reset',runtime:'cc',pendingNativeRollover:plan};
      let live:any={runtime:'cc',sessionId:'reset',state:'ready',process:{pid:101}};
      const stateManager={getSession:()=>state,updateSession:(_k:string,patch:any)=>Object.assign(state,patch),flushStrict:vi.fn()};
      const runtime={get:()=>live,kill:vi.fn(async()=>{live=undefined;}),
        spawn:vi.fn(async config=>(live={runtime:'cc',sessionId:config.sessionId,state:'ready',process:{pid:102}})),
        sendIdempotent:vi.fn(async()=>{})};
      const acquire=vi.fn(),reply=vi.fn();
      let accepted=false;
      const sessionControl=vi.fn(async request=>{
        expect(request.ref).toBe(ref);
        if(request.stage==='accept')accepted=true;
        return {status:'read_only',session_handover:{ref,wi:originalWi,source_native_id:'source',
          target_session_id:'target',runtime:'cc',prepared,accepted,target_session_exists:accepted,
          target_bootstrap_observed:accepted&&observed}};
      });
      await dispatchNativeWorkItemCommand({agent:{id:'pulse',runtime:'cc'} as AgentConfig,
        source:{channel:'telegram',eventId:'again',humanRef:'human',message:'/wi rollover '+wi},
        poolKey,runtime:runtime as unknown as CommandRuntime,stateManager:stateManager as never,
        acquire,sessionControl,reply});
      expect(acquire).not.toHaveBeenCalled();
      if(wi!==originalWi){
        expect(sessionControl.mock.calls.map(([r])=>r.stage)).toEqual(['inspect']);
        expect(runtime.kill).not.toHaveBeenCalled();
        expect(state.pendingNativeRollover).toEqual(plan);
        expect(reply).toHaveBeenCalledWith(expect.stringContaining('待接续的工作项是 '+originalWi));
      } else if(!prepared){
        expect(runtime.spawn).not.toHaveBeenCalled();
        expect(state.pendingNativeRollover).toBeUndefined();
        expect(reply).toHaveBeenCalledWith(expect.stringContaining('已清除旧轮换计划'));
      } else {
        expect(sessionControl.mock.calls.map(([r])=>r.stage)).toEqual(['inspect','accept','inspect']);
        expect(state.sessionId).toBe('target');
        expect(Boolean(state.pendingNativeRollover)).toBe(!observed);
        expect(reply).toHaveBeenCalledWith(expect.stringContaining(observed?'已在原 WI 接续':'后继接续尚待确认'));
      }
    } finally {rmSync(dir,{recursive:true,force:true});}
  });
  it('/wi switch leaves, starts the target session, enters it and briefs the new session',async()=>{
    const dir=mkdtempSync(join(tmpdir(),'core-switch-'));
    try {
      vi.stubEnv('RELAY_PI_RUNTIME_MANIFEST_PATH',nativeCoreFixture(dir));
      const poolKey='human:pulse';
      const state:any={poolKey,agentId:'pulse',sessionId:'old',runtime:'cc'};
      let live:any={runtime:'cc',sessionId:'old',state:'ready',process:{pid:101}};
      const pool={get:()=>live,send:vi.fn(),kill:vi.fn(async()=>{live=undefined;})};
      const acquire=async()=>{live=live??{runtime:'cc',sessionId:state.sessionId,state:'ready',process:{pid:202}};return poolKey;};
      const control=vi.fn(async(request:any)=>({status:'local_committed',
        work_item:{id:request.phase==='leave'?'wi_here':'wi_there',business_progress:'active'}}));
      await dispatchNativeWorkItemCommand({agent:{id:'pulse',runtime:'cc'} as AgentConfig,
        source:{channel:'telegram',eventId:'switch-1',humanRef:'human',message:'/wi switch wi_there'},poolKey,
        runtime:pool as unknown as CommandRuntime,acquire,control,reply:vi.fn(),newSessionId:()=>'fresh',
        stateManager:{getSession:()=>state,updateSession:(_k:string,p:any)=>Object.assign(state,p),flushStrict:vi.fn()} as any});
      expect(control.mock.calls.map(c=>[c[0].phase,c[0].pid])).toEqual([['leave',101],['enter',202]]);
      expect(state.sessionId).toBe('fresh');
      expect(state.workItemSessions.wi_here.unit.sessionId).toBe('old');
      expect(pool.send).toHaveBeenCalledTimes(1);
      expect(pool.send.mock.calls[0][1].content).toMatch(/^接手 wi_there[：。]/);
    } finally {rmSync(dir,{recursive:true,force:true});}
  });
  it('/wi switch into a planless standard draft briefs a read-only entry, never a held one',async()=>{
    const dir=mkdtempSync(join(tmpdir(),'core-switch-draft-'));
    try {
      vi.stubEnv('RELAY_PI_RUNTIME_MANIFEST_PATH',nativeCoreFixture(dir));
      const poolKey='human:pulse';
      const state:any={poolKey,agentId:'pulse',sessionId:'old',runtime:'cc'};
      let live:any={runtime:'cc',sessionId:'old',state:'ready',process:{pid:101}};
      const pool={get:()=>live,send:vi.fn(),kill:vi.fn(async()=>{live=undefined;})};
      const acquire=async()=>{live=live??{runtime:'cc',sessionId:state.sessionId,state:'ready',process:{pid:202}};return poolKey;};
      // harness cli.py: no start_work or continue_here, the switch_answer of the read with its start_card.
      const control=vi.fn(async(request:any)=>request.phase==='leave'
        ?{status:'local_committed',work_item:{id:'wi_here',business_progress:'active'}}
        :{status:'read_only',work_item:{id:'wi_draft',business_progress:'draft'},
          start_card:{title:'新草稿',local_work:'no_current_execution_grant'}});
      await dispatchNativeWorkItemCommand({agent:{id:'pulse',runtime:'cc'} as AgentConfig,
        source:{channel:'telegram',eventId:'switch-draft',humanRef:'human',message:'/wi switch wi_draft'},poolKey,
        runtime:pool as unknown as CommandRuntime,acquire,control,reply:vi.fn(),newSessionId:()=>'fresh',
        stateManager:{getSession:()=>state,updateSession:(_k:string,p:any)=>Object.assign(state,p),flushStrict:vi.fn()} as any});
      const content=pool.send.mock.calls[0][1].content as string;
      expect(content).toContain('接手 wi_draft：「新草稿」。');
      expect(content).toContain('执行权：不在本会话（local_work：no_current_execution_grant），按 pulse_work_item 开工判读办。');
      expect(content).toContain('这是草稿：先拟计划，计划采纳后才能开工。');
      expect(content).not.toContain('执行权：在本会话');
    } finally {rmSync(dir,{recursive:true,force:true});}
  });
  // The target's saved session may run another runtime than the one the switch left.
  for(const [from,to] of [['agy','cc'],['cc','agy'],['agy','agy']] as const)
  it('/wi switch '+from+'→'+to+' binds and briefs by the target session runtime',async()=>{
    const dir=mkdtempSync(join(tmpdir(),'core-switch-'+from+'-'+to+'-'));
    try {
      vi.stubEnv('RELAY_PI_RUNTIME_MANIFEST_PATH',nativeCoreFixture(dir));
      const poolKey='human:pulse';
      const unit=(runtime:'agy'|'cc',sessionId:string)=>runtime==='agy'
        ? {sessionId,runtime,agyConversation:{sessionId,conversationId:'agy-'+sessionId}}
        : {sessionId,runtime};
      const state:any={poolKey,agentId:'pulse',...unit(from,'here'),
        workItemSessions:{wi_20261122_002:{at:'t',unit:unit(to,'there')}}};
      const spawn=()=>state.runtime==='agy'
        ? {runtime:'agy',sessionId:state.sessionId,state:'idle',agyConversationId:state.agyConversation.conversationId}
        : {runtime:'cc',sessionId:state.sessionId,state:'ready',process:{pid:state.sessionId==='here'?101:202}};
      let live:any=spawn();
      // As the conversation runtime manager: only agy takes a WI usage binding.
      const bindRuntimeUsage=vi.fn((_k:string,_b:any)=>{
        if(live?.runtime!=='agy')throw new Error('Conversation runtime cc does not take a WI usage binding');
      });
      const pool={get:()=>live,send:vi.fn(async()=>{}),kill:vi.fn(async()=>{live=undefined;}),bindRuntimeUsage};
      const acquire=async()=>{live=live??spawn();return poolKey;};
      // The enter answer as the wire carries it: the entering session's own local_work in start_card.
      const control=vi.fn(async(request:any)=>({status:'local_committed',request_id:'channel.'+request.ref,
        work_item:{id:request.phase==='leave'?'wi_20261122_001':'wi_20261122_002',business_progress:'active'},
        ...(request.phase==='enter'?{start_card:{title:'目标工作',latest_checkpoint:'下一步：继续',local_work:'current_grant'}}:{})}));
      const reply=vi.fn(async()=>{});
      await dispatchNativeWorkItemCommand({agent:{id:'pulse',runtime:from} as unknown as AgentConfig,
        source:{channel:'telegram',eventId:'switch-'+from+'-'+to,humanRef:'human',message:'/wi switch wi_20261122_002'},poolKey,
        runtime:pool as unknown as CommandRuntime,acquire,control,reply,
        stateManager:{getSession:()=>state,updateSession:(_k:string,p:any)=>Object.assign(state,p),flushStrict:vi.fn()} as any});
      expect(control.mock.calls.map(c=>c[0].phase)).toEqual(['leave','enter']);
      expect(state.sessionId).toBe('there');
      expect(state.runtime).toBe(to);
      expect(pool.send).toHaveBeenCalledTimes(1);
      const content=(pool.send.mock.calls[0] as any)[1].content as string;
      expect(content).toMatch(/^切回 wi_20261122_002[：。][^]*人类用 \/wi switch/);
      if(to==='agy'){
        expect(bindRuntimeUsage).toHaveBeenCalledTimes(1);
        expect(state.agyWorkItemBinding).toMatchObject({sessionId:'there',usageBinding:{work_item_id:'wi_20261122_002',runtime:'agy'}});
        expect(bindRuntimeUsage).toHaveBeenCalledWith(poolKey,state.agyWorkItemBinding.usageBinding);
        expect(content).toContain('本运行时（agy）没有 pulse_work_item 工具，内核操作在终端用 `harness-native`');
        expect(content).toContain('不要重定向到工作区外的文件');
        expect(content).not.toContain('请用 pulse_work_item');
      }else{
        expect(bindRuntimeUsage).not.toHaveBeenCalled();
        expect(state.agyWorkItemBinding).toBeUndefined();
        expect(content).toContain('切回 wi_20261122_002：「目标工作」。');
        expect(content).toContain('最新检查点：下一步：继续');
        expect(content).toContain('执行权：在本会话。');
        // The switch card asks for the declaration and is marked, so no reminder; the human's proof stays bound.
        expect(content).toContain('不新建 WI。\n先声明本请求属于 WI wi_20261122_002。');
        const message=(pool.send.mock.calls[0] as any)[1];
        expect(message[NAMED_REQUEST_WI]).toBe('wi_20261122_002');
        expect(humanMessageProof(message)).toBeDefined();
        expect(withSessionWiReminder(message)).toBe(message);
        // A human pasting the same text gets the reminder: the text is never parsed.
        expect(withSessionWiReminder({type:'human',content}).content).toBe(content+'\n\n'+SESSION_WI_REMINDER);
      }
      expect(reply.mock.calls.map(c=>(c as any)[0]).join('\n')).not.toContain('用量绑定未能发出');
      expect(state.pendingWiSwitch).toMatchObject({phase:'entered',dest:{sessionId:'there',runtime:to}});
    } finally {rmSync(dir,{recursive:true,force:true});}
  });
  for(const to of ['cc','agy'] as const)
  it('a redelivered '+to+' continuation is chosen like the immediate one',async()=>{
    const poolKey='human:pulse';
    const dest=to==='agy'?{sessionId:'there',runtime:to,agyConversation:{sessionId:'there',conversationId:'agy-there'}}:{sessionId:'there',runtime:to};
    const state:any={poolKey,agentId:'pulse',...dest,pendingWiSwitch:{ref:'r'.repeat(64),target:'wi_20261122_002',
      origin:{sessionId:'here',runtime:'cc'},dest,resumed:true,agent:true,at:'t',phase:'entered'}};
    const live:any={runtime:to,sessionId:'there',state:'idle',...(to==='agy'?{agyConversationId:'agy-there'}:{process:{pid:202}})};
    const bindRuntimeUsage=vi.fn();
    const pool={get:()=>live,send:vi.fn(async(_k:string,_m:any,o?:any)=>{o?.onAccepted?.();}),bindRuntimeUsage};
    const stateManager={getSession:()=>state,updateSession:(_k:string,p:any)=>Object.assign(state,p),flushStrict:vi.fn()};
    expect(await settleWiSwitch({poolKey,runtime:pool as unknown as CommandRuntime,stateManager:stateManager as any,
      acquire:async()=>poolKey,reply:vi.fn(async()=>{}),agent:{id:'pulse'} as AgentConfig})).toBe(true);
    const content=(pool.send.mock.calls[0] as any)[1].content as string;
    expect(content).toMatch(/^\[Host WI switch: your own request_switch; this is not a new human decision\.\]\n切回 wi_20261122_002[：。][^]*你用 request_switch/);
    expect(content).toBe('[Host WI switch: your own request_switch; this is not a new human decision.]\n'
      +switchContinuation(state.pendingWiSwitch??{target:'wi_20261122_002',resumed:true,dest},'agent').text);
    const message=(pool.send.mock.calls[0] as any)[1];
    if(to==='agy')expect(message[NAMED_REQUEST_WI]).toBeUndefined();
    else{
      expect(content).toContain('不新建 WI。\n先声明本请求属于 WI wi_20261122_002。');
      expect(message[NAMED_REQUEST_WI]).toBe('wi_20261122_002');
      expect(withSessionWiReminder(message)).toBe(message);
      expect(withSessionWiReminder({type:'human',content}).content).toBe(content+'\n\n'+SESSION_WI_REMINDER);
    }
    if(to==='agy'){
      expect(content).toContain('本运行时（agy）没有 pulse_work_item 工具，内核操作在终端用 `harness-native`');
      expect(content).toContain('不要重定向到工作区外的文件');
      expect(bindRuntimeUsage).toHaveBeenCalledWith(poolKey,expect.objectContaining({work_item_id:'wi_20261122_002',runtime:'agy'}));
    }else{
      // The record carries no start facts (only a readback settled it): the right stays unconfirmed.
      expect(content).toContain('执行权：未确认，');
      expect(bindRuntimeUsage).not.toHaveBeenCalled();
    }
    expect(state.pendingWiSwitch).toBeUndefined();
  });
  it('a failed binding write after a committed /wi continue still hands the work over and says so',async()=>{
    const dir=mkdtempSync(join(tmpdir(),'core-continue-eio-'));
    try {
      vi.stubEnv('RELAY_PI_RUNTIME_MANIFEST_PATH',nativeCoreFixture(dir));
      const poolKey='human:asobi';
      const live:any={runtime:'agy',sessionId:'relay-session',agyConversationId:'conv-1',state:'idle'};
      const state:any={poolKey,agentId:'asobi',sessionId:'relay-session',runtime:'agy'};
      const stateManager={getSession:()=>state,updateSession:(_k:string,patch:any)=>Object.assign(state,patch),
        flushStrict:vi.fn(()=>{throw new Error('EIO: i/o error, write');})};
      const pool={get:()=>live,send:vi.fn(async()=>{}),bindRuntimeUsage:vi.fn()};
      const control=vi.fn(async(request:any)=>({status:'local_committed',request_id:'channel.'+request.ref,
        work_item:{id:'wi_20261122_053',business_progress:'active'}}));
      const reply=vi.fn(async(_text:string)=>{});
      await dispatchNativeWorkItemCommand({agent:{id:'asobi',runtime:'agy'} as unknown as AgentConfig,
        source:{channel:'telegram',eventId:'continue-eio',humanRef:'human',message:'/wi continue wi_20261122_053'},
        poolKey,runtime:pool as unknown as CommandRuntime,stateManager:stateManager as never,acquire:async()=>poolKey,control,reply});
      expect(pool.send).toHaveBeenCalledTimes(1);
      expect(reply.mock.calls.map(c=>c[0]).join('\n')).toContain('用量绑定未能写盘');
    } finally {rmSync(dir,{recursive:true,force:true});}
  });
  it('a state write that fails once while binding the switch target is retried by the next pass',async()=>{
    const poolKey='human:pulse';
    const dest={sessionId:'there',runtime:'agy' as const,agyConversation:{sessionId:'there',conversationId:'agy-there'}};
    const state:any={poolKey,agentId:'pulse',...dest,pendingWiSwitch:{ref:'e'.repeat(64),target:'wi_20261122_002',
      origin:{sessionId:'here',runtime:'cc'},dest,resumed:true,at:'t',phase:'entered'}};
    const live:any={runtime:'agy',sessionId:'there',state:'idle',agyConversationId:'agy-there'};
    const bindRuntimeUsage=vi.fn();
    const pool={get:()=>live,send:vi.fn(async(_k:string,_m:any,o?:any)=>{o?.onAccepted?.();}),bindRuntimeUsage};
    let failures=1;
    const stateManager={getSession:()=>state,updateSession:(_k:string,p:any)=>Object.assign(state,p),
      flushStrict:vi.fn(()=>{if(failures-->0)throw Object.assign(new Error('EIO: i/o error, write'),{code:'EIO'});})};
    const reply=vi.fn(async(_text:string)=>{});
    const pass=()=>settleWiSwitch({poolKey,runtime:pool as unknown as CommandRuntime,stateManager:stateManager as any,
      acquire:async()=>poolKey,reply,agent:{id:'pulse'} as AgentConfig});
    await pass();
    await new Promise(resolve=>setImmediate(resolve));
    expect(pool.send).not.toHaveBeenCalled();
    expect(state.pendingWiSwitch).toMatchObject({phase:'entered'});
    expect(reply.mock.calls.map(c=>c[0]).join('\n')).toContain('Relay 会再投递');
    // The next handover pass writes the binding and hands over the continuation.
    await pass();
    expect(state.agyWorkItemBinding).toMatchObject({sessionId:'there',conversationId:'agy-there',
      usageBinding:{work_item_id:'wi_20261122_002'}});
    expect(bindRuntimeUsage).toHaveBeenCalledTimes(1);
    expect(pool.send).toHaveBeenCalledTimes(1);
    expect((pool.send.mock.calls[0] as any)[1].content).toContain('切回 wi_20261122_002');
    expect(state.pendingWiSwitch).toBeUndefined();
  });
  it('/wi switch starts no business turn when the move stays unconfirmed',async()=>{
    const dir=mkdtempSync(join(tmpdir(),'core-switch-unknown-'));
    try {
      vi.stubEnv('RELAY_PI_RUNTIME_MANIFEST_PATH',nativeCoreFixture(dir));
      const poolKey='human:pulse';
      const state:any={poolKey,agentId:'pulse',sessionId:'old',runtime:'cc'};
      let live:any={runtime:'cc',sessionId:'old',state:'ready',process:{pid:101}};
      const pool={get:()=>live,send:vi.fn(),kill:vi.fn(async()=>{live=undefined;})};
      const acquire=async()=>{live=live??{runtime:'cc',sessionId:state.sessionId,state:'ready',process:{pid:202}};return poolKey;};
      const control=vi.fn(async(request:any)=>request.phase==='leave'
        ?{status:'local_committed',work_item:{id:'wi_here'}}
        :{status:'unknown',error:{code:'native_channel_result_unknown'}});
      const reply=vi.fn();
      await dispatchNativeWorkItemCommand({agent:{id:'pulse',runtime:'cc'} as AgentConfig,
        source:{channel:'telegram',eventId:'switch-unknown',humanRef:'human',message:'/wi switch wi_there'},poolKey,
        runtime:pool as unknown as CommandRuntime,acquire,control,reply,newSessionId:()=>'fresh',
        stateManager:{getSession:()=>state,updateSession:(_k:string,p:any)=>Object.assign(state,p),flushStrict:vi.fn()} as any});
      expect(reply.mock.calls[0][0]).toContain('结果未知');
      expect(pool.send).not.toHaveBeenCalled();
      expect(state.sessionId).toBe('old');
    } finally {rmSync(dir,{recursive:true,force:true});}
  });
  for(const profileUsesAlias of [false,true])it('directory aliases preserve one reviewed core: '+profileUsesAlias,()=>{
    const dir=realpathSync(mkdtempSync(join(tmpdir(),'core-alias-')));
    try {
      const manifest=nativeCoreFixture(dir),alias=join(dir,'home-alias');
      symlinkSync(dir,alias,'dir');
      const value=JSON.parse(readFileSync(manifest,'utf8'));
      const canonical={...value.workItemCoreHost};
      value.workItemCoreHost.python=join(alias,'python');
      if(profileUsesAlias)value.profiles.daily.workItemCoreHost.python=join(alias,'python');
      writeFileSync(manifest,JSON.stringify(value));
      vi.stubEnv('RELAY_PI_RUNTIME_MANIFEST_PATH',manifest);
      expect(nodeWorkItemCore()).toEqual(canonical);
      const other=join(dir,'other-python');writeFileSync(other,'different',{mode:0o755});
      value.workItemCoreHost.python=other;writeFileSync(manifest,JSON.stringify(value));
      expect(()=>nodeWorkItemCore()).toThrow('Installed node core differs');
    } finally {rmSync(dir,{recursive:true,force:true});}
  });
  it('an installed node missing its core cannot reopen legacy controllers',()=>{
    const dir=realpathSync(mkdtempSync(join(tmpdir(),'core-required-')));
    try {
      const manifest=nativeCoreFixture(dir),map=join(dir,'paths.json');
      const value=JSON.parse(readFileSync(manifest,'utf8'));delete value.workItemCoreHost;
      writeFileSync(manifest,JSON.stringify(value));
      writeFileSync(map,JSON.stringify({schema:'pulse_relay_paths/v1',root:dir,paths:{relayConfig:join(dir,'relay.json'),cronConfig:join(dir,'cron.json'),dataDir:dir,piManifest:manifest}}));
      vi.stubEnv('PULSE_RELAY_PATHS',map);vi.stubEnv('RELAY_PI_RUNTIME_MANIFEST_PATH',manifest);
      expect(()=>nodeWorkItemCore()).toThrow('legacy fallback is retired');
    } finally {rmSync(dir,{recursive:true,force:true});}
  });
});

describe('allocated workspace readback',()=>{
  const row={work_item_id:'wi_1',resource_id:'workspace.op_1.0',path:'/m/wi_1/ws',
    write:['/m/wi_1/ws','/r/.git/worktrees/ws'],deny:['/m/wi_1/ws/.git']};
  it('keeps the kernel rows and opens none when an older kernel names none',()=>{
    expect(allocatedWorkspaces([row])).toEqual([{workItemId:'wi_1',resourceId:'workspace.op_1.0',path:'/m/wi_1/ws',
      write:row.write,deny:row.deny}]);
    expect(allocatedWorkspaces(undefined)).toEqual([]);
  });
  it('fails the whole readback on a malformed row instead of opening part of it',()=>{
    for(const bad of [{...row,write:['relative']},{...row,deny:'x'},{...row,write:['/other',row.path]},{...row,path:1}])
      expect(()=>allocatedWorkspaces([row,bad])).toThrow('session_workspaces_unavailable');
    expect(()=>allocatedWorkspaces({})).toThrow('session_workspaces_unavailable');
  });
});

describe('native channel failures', () => {
  const request={ref:'a'.repeat(64),pid:101,phase:'leave' as const};
  it.each([
    ['timeout',Object.assign(new Error('t'),{killed:true,signal:'SIGTERM',code:null}),'native_channel_timeout'],
    ['overflow',Object.assign(new Error('o'),{killed:true,code:'ERR_CHILD_PROCESS_STDIO_MAXBUFFER'}),'native_channel_output_overflow'],
    ['exit',Object.assign(new Error('e'),{code:1}),'native_channel_exit_1'],
    ['non-JSON',null,'native_channel_result_unknown'],
  ] as const)('logs the cause and answers unknown with a readable code: %s', (_name,error,code) => {
    const log=vi.spyOn(console,'error').mockImplementation(()=>{});
    try {
      const result=readNativeChannel(request,error as any,'{"status":"local_comm','one\nTraceback\nValueError: bad\n');
      expect(result).toEqual({status:'unknown',request_id:'channel.'+'a'.repeat(64)+'.leave',error:{code}});
      expect(log).toHaveBeenCalledTimes(1);
      expect(log.mock.calls[0]![0]).toMatchObject({msg:'Native channel core diagnostic',code,phase:'leave',
        stderrTail:['one','Traceback','ValueError: bad']});
    } finally {log.mockRestore();}
  });

  it('a JSON answer is returned as it is; a refusal with its exit code is also logged', () => {
    const log=vi.spyOn(console,'error').mockImplementation(()=>{});
    try {
      expect(readNativeChannel(request,null,'{"status":"local_committed"}','')).toEqual({status:'local_committed'});
      expect(log).not.toHaveBeenCalled();
      const refused=readNativeChannel(request,Object.assign(new Error('x'),{code:2}) as any,
        '{"status":"rejected","error":{"code":"domain_conflict"}}','');
      expect(refused.error?.code).toBe('domain_conflict');
      expect(log.mock.calls[0]![0]).toMatchObject({code:'domain_conflict',exitCode:2});
    } finally {log.mockRestore();}
  });
});


it('retries the complete failed canonical plan from an authenticated original rollover command with no live process',async()=>{
  const {createMaintenanceBarrier}=await import('../src/maintenance-barrier.js');
  const {createConversationRuntimeManager}=await import('../src/conversation-runtime.js');
  const {rolloverNativeSession}=await import('../src/native-session-rollover.js');
  const dir=mkdtempSync(join(tmpdir(),'native-rollover-failed-retry-')),poolKey='human:pulse',ref='a'.repeat(64),wi='wi_fixture';
  vi.stubEnv('RELAY_PI_RUNTIME_MANIFEST_PATH',nativeCoreFixture(dir));
  const state:any={poolKey,agentId:'pulse',sessionId:'source',runtime:'cc',status:'active',lastActivity:Date.now(),turnCount:0,maxTurns:100,pendingNativeRollover:{ref,sourceSessionId:'source',runtime:'cc'}};
  const stateManager={getSession:()=>state,updateSession:(_key:string,patch:any)=>Object.assign(state,patch),flushStrict:vi.fn()} as never;
  const barrier=createMaintenanceBarrier(),start=barrier.startupResumeByKey(),runtime=createConversationRuntimeManager({barrier});
  let live:any,observed=false,accepted=false,calls=0,fail=true;
  const send=vi.fn(async()=>{observed=true;});
  runtime.register({id:'cc',spawn:async config=>(live={tenantId:poolKey,runtime:'cc',sessionId:config.sessionId,state:'ready',process:{pid:102}}),get:()=>live,getAll:()=>live?[live]:[],getStatus:()=>[],send,kill:async()=>{live=undefined;},killAll:async()=>{},on:()=>{},dispose:()=>{},emitShutdown:()=>new Set()} as never);
  const sessionControl=vi.fn(async(request:any)=>{if(request.stage==='accept')accepted=true;return {status:'read_only',session_handover:{ref,wi,source_native_id:'source',target_session_id:'target',runtime:'cc',prepared:true,accepted,target_session_exists:observed,target_bootstrap_observed:observed}};});
  const agent={id:'pulse',name:'Pulse',emoji:'P',runtime:'cc',workspace:'/tmp'} as AgentConfig;
  try{
    let initial!:Promise<void>;
    start(register=>{initial=register(poolKey,async ticket=>{calls++;if(fail)throw new Error('first phase unavailable');await rolloverNativeSession({poolKey,agent,runtime,stateManager,channel:'telegram',control:sessionControl as never,recovery:ticket});});});
    await expect(initial).rejects.toThrow('first phase unavailable');expect(runtime.get(poolKey)).toBeUndefined();
    fail=false;const reply=vi.fn(async()=>{}),acquire=vi.fn();
    await dispatchNativeWorkItemCommand({poolKey,agent,runtime,stateManager,acquire,reply,sessionControl:sessionControl as never,
      source:{channel:'telegram',eventId:'original-retry',humanRef:'human',message:'/wi rollover '+wi}});
    expect(calls).toBe(2);expect(acquire).not.toHaveBeenCalled();expect(send).toHaveBeenCalledTimes(1);
    expect(state.pendingNativeRollover).toBeUndefined();expect(barrier.status().recovery?.conversations).toEqual([]);
    expect(reply).toHaveBeenCalledWith(expect.stringContaining('已在原 WI 接续'));
  }finally{runtime.dispose();rmSync(dir,{recursive:true,force:true});}
});

it('shows the current goal-map version of an exploratory WI in its status reply',()=>{
  const view=(maps:unknown[])=>({status:'read_only',work_item:{id:'wi_explore',business_progress:'active'},
    result:{current_observation:{profile:'exploratory',exploratory:{operating_area:'OA-PULSE',goal_maps:maps}}}}) as never;
  expect(nativeChannelReply(view([{version:1},{version:2}]))).toContain('摸索图：第 2 版');
  // The human copies the command with this WI and version filled in.
  expect(nativeChannelReply(view([{version:1},{version:2}]))).toContain('/wi decide wi_explore v2 <石头> <结论>');
  expect(nativeChannelReply(view([]))).not.toContain('/wi decide');
  expect(nativeChannelReply(view([]))).toContain('摸索图：尚无');
  const standard={status:'read_only',work_item:{id:'wi_std',business_progress:'active'},result:{current_observation:{profile:'standard'}}} as never;
  expect(nativeChannelReply(standard)).not.toContain('摸索图');
});
