import {it,expect} from 'vitest';
import {Client} from '@modelcontextprotocol/sdk/client/index.js';
import {StdioClientTransport} from '@modelcontextprotocol/sdk/client/stdio.js';
import {mkdtempSync,mkdirSync,writeFileSync,readFileSync,readdirSync,realpathSync,rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {dirname,join,resolve} from 'node:path';
import {spawnSync} from 'node:child_process';
import {canonicalPython} from './helpers/canonical-python.js';

it('the real MCP transport exposes the same core and preserves an unknown request across restart',async()=>{
  const root=realpathSync(mkdtempSync(join(tmpdir(),'native-mcp-')));
  const python=join(root,'fixture-host'),record=join(root,'observed.json');
  // Explicit transport fixture, not a native identity or a production decision.
  writeFileSync(python,`#!${process.execPath}
const fs=require('node:fs');const a=process.argv.slice(2);const action=a[3];
if(action==='identity'){console.log(JSON.stringify({schema:'harness.native_identity/v1',principal:{actor:'fixture',session:'fixture-session',surface:'fixture'}}));}
else {let s='';process.stdin.on('data',c=>s+=c);process.stdin.on('end',()=>{
const v=JSON.parse(s);let old;try{old=JSON.parse(fs.readFileSync(${JSON.stringify(record)},'utf8'))}catch{}
if(!old){fs.writeFileSync(${JSON.stringify(record)},JSON.stringify(v));process.stdout.write('lost result');}
else {console.log(JSON.stringify({status:'local_committed',request_id:v.request_id,original:old.request_id,same:JSON.stringify(v)===JSON.stringify(old)}));}
});}
`,{mode:0o700});
  let client:Client|undefined;
  async function connect(){
    const c=new Client({name:'isolated-protocol-test',version:'1'});
    await c.connect(new StdioClientTransport({command:process.execPath,
      args:[resolve('runtime/cc-work-item-core.mjs')],env:{HOME:root,PULSE_STATS_ACCOUNT_HOME:root,
        PULSE_WORK_ITEM_CORE_HOST:JSON.stringify({python,entrypoint:join(root,'fixture.pyz')}),
        PULSE_CORE_REQUEST_STATE_ROOT:join(root,'requests')}}));return c;
  }
  try {
    client=await connect();
    const listed=await client.listTools();
    expect(listed.tools.map(t=>t.name)).toEqual(['pulse_work_item','pulse_jobs']);
    expect(JSON.stringify(listed)).not.toContain('scl_intent');
    const args={action:'execute',work_item_id:'wi_fixture',intent:'checkpoint',input:{summary:'private transport fixture'}};
    const first=await client.callTool({name:'pulse_work_item',arguments:args});
    expect(JSON.stringify(first)).toContain('unknown');
    const original=JSON.parse(readFileSync(record,'utf8'));
    await client.close();client=await connect();
    const second=await client.callTool({name:'pulse_work_item',arguments:args});
    expect(JSON.stringify(second)).toContain('local_committed');
    expect(JSON.stringify(second)).toContain(original.request_id);
    expect(JSON.stringify(second)).toContain('"same":true');
  } finally {await client?.close();rmSync(root,{recursive:true,force:true});}
},15000);

it('the real CC MCP protocol keeps rollover custody until its original exact resume posts the notice',async()=>{
  const root=realpathSync(mkdtempSync(join(tmpdir(),'native-mcp-rollover-')));
  const python=join(root,'fixture-host'),record=join(root,'original.json'),calls=join(root,'calls.jsonl');
  writeFileSync(python,`#!${process.execPath}
const fs=require('node:fs');const a=process.argv.slice(2),action=a[3];
const wi='wi_20261112_293';
fs.appendFileSync(${JSON.stringify(calls)},JSON.stringify(a)+'\\n');
if(action==='identity'){console.log(JSON.stringify({schema:'harness.native_identity/v1',principal:{actor:'fixture',session:'same-original',surface:'fixture'}}));}
else if(action==='execute'){let s='';process.stdin.on('data',c=>s+=c);process.stdin.on('end',()=>{fs.writeFileSync(${JSON.stringify(record)},s);process.stdout.write('lost after commit before notice');});}
else {const v=JSON.parse(fs.readFileSync(${JSON.stringify(record)},'utf8'));const rid=a[a.indexOf('--request-id')+1];
if(rid!==v.request_id||a[a.indexOf('--wi')+1]!==wi)throw new Error('not original request');
if(action==='inspect')console.log(JSON.stringify({status:'read_only',result:{request_observation:{state:'committed'}},next_action:{action:'resume',work_item_id:wi,request_id:rid}}));
else if(action==='resume')console.log(JSON.stringify({status:'read_only',next_action:{agent_action:'End this turn now and record nothing more; wait for Host handover. Posted means notice persisted, not WI continuation.'},session_handover_request:{status:'posted',ref:'a'.repeat(64),work_item_id:wi,request_id:rid}}));
}
`,{mode:0o700});
  let client:Client|undefined;
  const custody=()=>readdirSync(join(root,'requests')).flatMap(d=>readdirSync(join(root,'requests',d)).filter(f=>f.endsWith('.json')).map(f=>join(root,'requests',d,f)));
  const connect=async()=>{
    const c=new Client({name:'isolated-rollover-protocol',version:'1'});
    await c.connect(new StdioClientTransport({command:process.execPath,args:[resolve('runtime/cc-work-item-core.mjs')],
      env:{HOME:root,PULSE_STATS_ACCOUNT_HOME:root,PULSE_WORK_ITEM_CORE_HOST:JSON.stringify({python,entrypoint:join(root,'fixture.pyz')}),PULSE_CORE_REQUEST_STATE_ROOT:join(root,'requests')}}));
    return c;
  };
  try {
    client=await connect();
    await client.callTool({name:'pulse_work_item',arguments:{action:'execute',work_item_id:'wi_20261112_293',intent:'request_rollover',input:{summary:'same original'}}});
    const original=JSON.parse(readFileSync(record,'utf8'));
    expect(custody()).toHaveLength(1);
    await client.close();client=await connect();
    await client.callTool({name:'pulse_work_item',arguments:{action:'inspect',work_item_id:'wi_20261112_293',view:'request',request_id:original.request_id}});
    expect(custody()).toHaveLength(1);
    const resumed=await client.callTool({name:'pulse_work_item',arguments:{action:'resume',work_item_id:'wi_20261112_293',request_id:original.request_id}});
    const brief=(resumed.content as any)[0].text;
    expect(brief).toContain('End this turn now and record nothing more');
    expect(brief).toContain('wait for Host handover');
    expect(brief).toContain('not WI continuation');
    expect(brief).not.toContain('record_work');
    expect(brief.length).toBeLessThanOrEqual(512);
    expect(custody()).toHaveLength(0);
    const invoked=readFileSync(calls,'utf8').trim().split('\n').map(s=>JSON.parse(s));
    expect(invoked.find(a=>a[3]==='resume').slice(-5)).toEqual(['resume','--wi','wi_20261112_293','--request-id',original.request_id]);
  }finally{await client?.close();rmSync(root,{recursive:true,force:true});}
},15000);

it.each(['posted','blocked'])('the real CC MCP protocol handles implicit-WI rollover notice %s without guessing its binding',async outcome=>{
  const root=realpathSync(mkdtempSync(join(tmpdir(),'native-mcp-implicit-rollover-')));
  const python=join(root,'fixture-host'),record=join(root,'envelope.json');
  writeFileSync(python,`#!${process.execPath}
const fs=require('node:fs'),action=process.argv.slice(2)[3],wi='wi_20261112_293';
if(action==='identity')console.log(JSON.stringify({schema:'harness.native_identity/v1',principal:{actor:'fixture',session:'same-original',surface:'fixture'}}));
else if(action==='execute'){let s='';process.stdin.on('data',c=>s+=c);process.stdin.on('end',()=>{
const v=JSON.parse(s);fs.writeFileSync(${JSON.stringify(record)},s);if(v.work_item_id!==undefined)throw new Error('native must resolve WI');
const result={request_observation:{state:'committed'},original_request_result:{work_item_id:wi}};
if(${JSON.stringify(outcome)}==='posted')console.log(JSON.stringify({status:'local_committed',request_id:v.request_id,work_item:{id:wi},result,session_handover_request:{status:'posted',ref:'a'.repeat(64),work_item_id:wi,request_id:v.request_id}}));
else console.log(JSON.stringify({status:'unknown',request_id:v.request_id,work_item:{id:wi},result,error:{code:'rollover_notice_blocked',retryable:false,reason:'The original request is committed; its Host notice is not confirmed'},next_action:{agent_action:'Stop; ask the Host operator to repair this notice. Keep the original WI/request; do not repeat execute or resume.'}}));
});}
`,{mode:0o700});
  const client=new Client({name:'isolated-implicit-rollover',version:'1'});
  try {
    await client.connect(new StdioClientTransport({command:process.execPath,args:[resolve('runtime/cc-work-item-core.mjs')],
      env:{HOME:root,PULSE_STATS_ACCOUNT_HOME:root,PULSE_WORK_ITEM_CORE_HOST:JSON.stringify({python,entrypoint:join(root,'fixture.pyz')}),PULSE_CORE_REQUEST_STATE_ROOT:join(root,'requests')}}));
    const answer=await client.callTool({name:'pulse_work_item',arguments:{action:'execute',intent:'request_rollover',input:{summary:'original frontier'}}});
    const brief=(answer.content as any)[0].text;
    expect(JSON.parse(readFileSync(record,'utf8')).work_item_id).toBeUndefined();
    expect(brief).toContain('wi: wi_20261112_293');
    const custody=readdirSync(join(root,'requests')).flatMap(d=>readdirSync(join(root,'requests',d)).filter(f=>f.endsWith('.json')));
    expect(custody).toHaveLength(outcome==='posted'?0:1);
    if(outcome==='blocked'){
      expect(brief).toContain('do not repeat execute or resume');
      expect(brief).not.toContain('"action":"resume"');
      expect(brief).toContain('original request: committed');
    }
  }finally{await client.close();rmSync(root,{recursive:true,force:true});}
},15000);

it('lists and answers the read-only pulse_stats query where the Stats release is installed',async()=>{
  const root=realpathSync(mkdtempSync(join(tmpdir(),'native-mcp-stats-')));
  const python=join(root,'.local/share/coevolution/python-env/bin/python');
  const script=join(root,'.local/share/pulse/stats/current/Stats/exporter/pulse-stats-query.py');
  mkdirSync(dirname(python),{recursive:true});mkdirSync(dirname(script),{recursive:true});
  writeFileSync(script,'# fixture\n');
  // Fixture interpreter echoes the argv and environment it was given.
  writeFileSync(python,`#!${process.execPath}
console.log(JSON.stringify({schema:'pulse_stats_query/v1',status:'ok',errors:[],
  result:{argv:process.argv.slice(2),home:process.env.HOME,relay:Object.keys(process.env).filter(k=>k.startsWith('PULSE_'))}}));
`,{mode:0o700});
  const client=new Client({name:'isolated-stats-test',version:'1'});
  try {
    await client.connect(new StdioClientTransport({command:process.execPath,
      args:[resolve('runtime/cc-work-item-core.mjs')],env:{HOME:join(root,'agent-home'),PULSE_STATS_ACCOUNT_HOME:root,
        PULSE_WORK_ITEM_CORE_HOST:JSON.stringify({python:join(root,'none'),entrypoint:join(root,'none.pyz')}),
        PULSE_CORE_REQUEST_STATE_ROOT:join(root,'requests')}}));
    const listed=await client.listTools();
    expect(listed.tools.map(t=>t.name)).toEqual(['pulse_work_item','pulse_stats','pulse_jobs']);
    const answer=await client.callTool({name:'pulse_stats',arguments:{query:'cost',period:'week',group:'agent'}});
    expect(answer.isError).toBe(false);
    const value=JSON.parse((answer.content as any)[0].text);
    expect(value.result.argv).toEqual(['-I','-B',script,'cost','--period','week','--group','agent','--json']);
    expect(value.result.home).toBe(root);
    expect(value.result.relay).toEqual([]);
    const rejected=await client.callTool({name:'pulse_stats',arguments:{query:'cost',path:'/etc/passwd'}});
    expect(rejected.isError).toBe(true);
    expect(JSON.stringify(rejected)).toContain('Unknown pulse_stats argument');
  } finally {await client.close();rmSync(root,{recursive:true,force:true});}
},15000);

it('the real CC bridge names the outcome of each call, and the ComputeCost evidence hook reads only that',async()=>{
  const root=realpathSync(mkdtempSync(join(tmpdir(),'native-mcp-outcome-')));
  const python=join(root,'fixture-host'),evidence=join(root,'evidence');
  // Explicit kernel fixture: each intent or action answers with one kernel status.
  writeFileSync(python,`#!${process.execPath}
const a=process.argv.slice(2),action=a[3],wi='wi_20261127_089';
const say=v=>console.log(JSON.stringify(v));
if(action==='identity')say({schema:'harness.native_identity/v1',principal:{actor:'fixture',session:'outcome',surface:'fixture'}});
else if(action==='resume')say({status:'unknown',request_id:null,work_item:{id:wi,local_revision:3},error:{code:'ledger_commit_unknown',retryable:false,reason:'fixture'}});
else if(action==='inspect')say({status:'read_only',request_id:a[a.indexOf('--request-id')+1],work_item:{id:wi,local_revision:3},
  result:{original_request_result:{work_item_id:wi},request_observation:{state:'committed'}}});
else {let s='';process.stdin.on('data',c=>s+=c);process.stdin.on('end',()=>{const v=JSON.parse(s);
  if(v.intent==='checkpoint')say({status:'local_committed',request_id:v.request_id,work_item:{id:wi,local_revision:4}});
  else if(v.intent==='create_child')say({status:'local_committed',request_id:v.request_id,work_item:{id:'wi_20261204_001',local_revision:1}});
  else if(v.intent==='refused')say({status:'rejected',request_id:v.request_id,error:{code:'invalid_input',retryable:false,reason:'fixture'}});
  else process.stdout.write('lost result');});}
`,{mode:0o700});
  const client=new Client({name:'isolated-call-outcome',version:'1'});
  const wi='wi_20261127_089';
  // request_id: the envelope id the call sent (executes only; 'tool.*' stands for the bridge's own hash);
  // work_item_id: the WI the kernel resolved, else the argument.
  type Outcome={call_status:string,kernel_status:string|null,request_status?:string,request_id?:string,work_item_id?:string};
  const cases:Array<[string,Record<string,unknown>,Outcome]>=[
    ['execute committed',{action:'execute',work_item_id:wi,intent:'checkpoint',input:{summary:'x'}},
      {call_status:'ok',kernel_status:'local_committed',request_id:'tool.*',work_item_id:wi}],
    ['execute unknown',{action:'execute',work_item_id:wi,intent:'lose',input:{summary:'x'},request_id:'req.lost'},
      {call_status:'failed',kernel_status:'unknown',request_id:'req.lost',work_item_id:wi}],
    ['execute creating a WI',{action:'execute',intent:'create_child',input:{summary:'x'},request_id:'req.child'},
      {call_status:'ok',kernel_status:'local_committed',request_id:'req.child',work_item_id:'wi_20261204_001'}],
    ['resume unknown',{action:'resume',work_item_id:wi},{call_status:'failed',kernel_status:'unknown',work_item_id:wi}],
    ['resume unknown, paged',{action:'resume',work_item_id:wi,path:'status'},{call_status:'failed',kernel_status:'unknown',work_item_id:wi}],
    ['identity',{action:'identity'},{call_status:'ok',kernel_status:null}],
    ['request read back, committed',{action:'inspect',work_item_id:wi,view:'request',request_id:'req.done'},
      {call_status:'ok',kernel_status:'read_only',request_status:'committed',work_item_id:wi}],
    ['request read back, unknown',{action:'inspect',work_item_id:wi,view:'request',request_id:'req.lost',path:'status'},
      {call_status:'ok',kernel_status:null,request_status:'unknown'}],
    ['MCP refusal',{action:'execute',work_item_id:wi,intent:'refused',input:{summary:'x'}},
      {call_status:'failed',kernel_status:'rejected',request_id:'tool.*',work_item_id:wi}],
  ];
  try {
    await client.connect(new StdioClientTransport({command:process.execPath,args:[resolve('runtime/cc-work-item-core.mjs')],
      env:{HOME:root,PULSE_STATS_ACCOUNT_HOME:root,PULSE_WORK_ITEM_CORE_HOST:JSON.stringify({python,entrypoint:join(root,'fixture.pyz')}),PULSE_CORE_REQUEST_STATE_ROOT:join(root,'requests')}}));
    const inputs:string[]=[];
    for(const [name,args,outcome] of cases){
      const answer=await client.callTool({name:'pulse_work_item',arguments:args});
      const blocks=answer.content as Array<{type:string,text:string}>;
      const last=blocks.at(-1)!.text;
      expect(last.startsWith('pulse_call: '),name).toBe(true);
      const call=JSON.parse(last.slice('pulse_call: '.length));
      if(outcome.request_id==='tool.*'){expect(call.request_id,name).toMatch(/^tool\.[0-9a-f]{64}$/);call.request_id='tool.*';}
      expect(call,name).toEqual(outcome);
      // CC hands a PostToolUse hook the result's content blocks as tool_response.
      inputs.push(JSON.stringify({session_id:'cc-session',hook_event_name:'PostToolUse',tool_name:'mcp__pulse__pulse_work_item',
        tool_input:args,tool_response:blocks,tool_use_id:'toolu_'+inputs.length,duration_ms:5}));
    }
    const hook=resolve('../ComputeCost/runtime/cc-wi-evidence-hook.py');
    const runner='import importlib.util, io, sys\nspec=importlib.util.spec_from_file_location("hook", sys.argv[1]); m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n'
      +'for line in sys.stdin.read().splitlines(): m.main(io.StringIO(line), sys.argv[2])\n';
    const run=spawnSync(canonicalPython,['-c',runner,hook,evidence],{input:inputs.join('\n'),encoding:'utf8',env:{PATH:process.env['PATH'] ?? ''}});
    expect(run.status,run.stderr).toBe(0);
    const rows=readdirSync(evidence).flatMap(f=>readFileSync(join(evidence,f),'utf8').trim().split('\n').map(l=>JSON.parse(l)));
    expect(rows.map(r=>[r.call_id,r.ok])).toEqual(cases.map(([, ,o],i)=>['toolu_'+i,o.call_status==='ok']));
    // The hook copies the call's request_id and the resolved WI into the record.
    const byCall=Object.fromEntries(rows.map(r=>[r.call_id,r]));
    expect([byCall['toolu_2'].request_id,byCall['toolu_2'].wi,byCall['toolu_2'].action]).toEqual(['req.child','wi_20261204_001','execute']);
    expect(byCall['toolu_0'].request_id).toMatch(/^tool\.[0-9a-f]{64}$/);
    expect([byCall['toolu_3'].request_id,byCall['toolu_3'].action]).toEqual([null,'resume']);
  }finally{await client.close();rmSync(root,{recursive:true,force:true});}
},20000);
